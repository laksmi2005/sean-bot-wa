import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import dotenv from 'dotenv';
import pino from 'pino';
import qrcode from 'qrcode-terminal';
import makeWASocket, {
  DisconnectReason,
  downloadMediaMessage,
  fetchLatestBaileysVersion,
  jidNormalizedUser,
  useMultiFileAuthState,
} from '@whiskeysockets/baileys';
import { AgentClient } from './agentClient.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const PROJECT_ROOT = path.resolve(__dirname, '..');

dotenv.config({ path: path.join(PROJECT_ROOT, '.env') });

const AUTH_DIR = path.join(PROJECT_ROOT, 'auth_info_baileys');
const INBOX_DIR = path.join(PROJECT_ROOT, 'inbox');
const LOG_DIR = path.join(PROJECT_ROOT, 'logs');
const LOG_FILE = path.join(LOG_DIR, 'bot.log');
const ALLOW_SELF_CHAT = (process.env.ALLOW_SELF_CHAT || 'true').toLowerCase() === 'true';
const ALLOWED_NUMBERS = parseAllowedNumbers(process.env.ALLOWED_NUMBERS || '');
const BOT_NAME = (process.env.BOT_NAME || 'Sean').trim() || 'Sean';
const MAX_WA_CHUNK = 3500;
const MAX_INBOUND_MEDIA_BYTES = Number(process.env.MAX_INBOUND_MEDIA_MB || 15) * 1024 * 1024;
const MAX_OUTBOUND_MEDIA_BYTES = Number(process.env.MAX_OUTBOUND_MEDIA_MB || 50) * 1024 * 1024;
const MAX_OUTBOUND_FILES = Number(process.env.MAX_OUTBOUND_FILES || 10);
const MESSAGE_BATCH_MS = Number(process.env.MESSAGE_BATCH_MS || 3500);
const BOT_ZERO_WIDTH_MARKER = '\u200B';
const BOT_START_EPOCH_SEC = Math.floor(Date.now() / 1000) - 5;

const agentClient = new AgentClient(PROJECT_ROOT);
const sentMessageIds = new Set();
const pendingBatches = new Map();

function toUnixSeconds(ts) {
  if (!ts) return 0;
  if (typeof ts === 'number') return ts;
  if (typeof ts.toNumber === 'function') return ts.toNumber();
  if (typeof ts.low === 'number') return ts.low;
  return Number(ts) || 0;
}

function logLine(level, message) {
  const line = `[${new Date().toISOString()}] [${level}] ${message}`;
  if (level === 'ERROR') {
    console.error(line);
  } else {
    console.log(line);
  }
  try {
    fs.mkdirSync(LOG_DIR, { recursive: true });
    fs.appendFileSync(LOG_FILE, `${line}\n`, 'utf-8');
  } catch {
    // Ignore file log errors
  }
}

function parseAllowedNumbers(raw) {
  return raw
    .split(',')
    .map((item) => item.replace(/\D/g, ''))
    .filter(Boolean)
    .flatMap((digits) => (digits.startsWith('0') ? [digits, `62${digits.slice(1)}`] : [digits]));
}

function extractPhoneDigits(jid) {
  if (!jid || typeof jid !== 'string') return '';
  const normalized = jidNormalizedUser(jid);
  const local = normalized.split('@')[0] || '';
  return local.split(':')[0].replace(/\D/g, '');
}

function unwrapMessageContent(rawMsg) {
  if (!rawMsg) return null;
  if (rawMsg.ephemeralMessage?.message) {
    return unwrapMessageContent(rawMsg.ephemeralMessage.message);
  }
  if (rawMsg.viewOnceMessage?.message) {
    return unwrapMessageContent(rawMsg.viewOnceMessage.message);
  }
  if (rawMsg.viewOnceMessageV2?.message) {
    return unwrapMessageContent(rawMsg.viewOnceMessageV2.message);
  }
  return rawMsg;
}

function extractMessageText(msg) {
  const m = unwrapMessageContent(msg.message);
  if (!m) return '';
  return (
    m.conversation ||
    m.extendedTextMessage?.text ||
    m.imageMessage?.caption ||
    m.videoMessage?.caption ||
    m.documentMessage?.caption ||
    ''
  ).trim();
}

function extFromMime(mimeType) {
  if (!mimeType) return '.bin';
  if (mimeType.includes('png')) return '.png';
  if (mimeType.includes('jpeg') || mimeType.includes('jpg')) return '.jpg';
  if (mimeType.includes('webp')) return '.webp';
  if (mimeType.includes('ogg')) return '.ogg';
  if (mimeType.includes('mpeg') || mimeType.includes('mp3')) return '.mp3';
  if (mimeType.includes('mp4')) return '.mp4';
  if (mimeType.includes('quicktime') || mimeType.includes('mov')) return '.mov';
  if (mimeType.includes('webm')) return '.webm';
  if (mimeType.includes('pdf')) return '.pdf';
  if (mimeType.includes('plain')) return '.txt';
  return '.bin';
}

async function extractInboundAttachments(sock, msg) {
  const m = unwrapMessageContent(msg.message);
  if (!m) return [];

  const mediaNode =
    m.imageMessage ||
    m.documentMessage ||
    m.audioMessage ||
    m.videoMessage ||
    m.ptvMessage;
  if (!mediaNode) return [];

  const fileSize = Number(mediaNode.fileLength || 0);
  if (fileSize > MAX_INBOUND_MEDIA_BYTES) {
    const maxMb = Math.round(MAX_INBOUND_MEDIA_BYTES / (1024 * 1024));
    throw new Error(
      `Ukuran file/video terlalu besar (${Math.round(fileSize / (1024 * 1024))} MB). Maksimal ${maxMb} MB agar tetap muat di kuota Free Tier.`
    );
  }

  const rawMime = mediaNode.mimetype || 'application/octet-stream';
  const mimeType = rawMime.split(';')[0].trim().toLowerCase();
  const rawName =
    m.documentMessage?.fileName ||
    `wa_${Date.now()}${extFromMime(mimeType)}`;
  const safeName = `${Date.now()}_${path.basename(rawName).replace(/[^a-zA-Z0-9._-]/g, '_')}`;

  fs.mkdirSync(INBOX_DIR, { recursive: true });
  const targetPath = path.join(INBOX_DIR, safeName);

  const buffer = await downloadMediaMessage(
    msg,
    'buffer',
    {},
    {
      logger: pino({ level: 'silent' }),
      reuploadRequest: sock.updateMediaMessage,
    }
  );
  fs.writeFileSync(targetPath, buffer);

  return [
    {
      path: targetPath,
      fileName: safeName,
      mimeType,
    },
  ];
}

function splitMessage(text, chunkSize = MAX_WA_CHUNK) {
  if (text.length <= chunkSize) return [text];
  const chunks = [];
  let remaining = text;
  while (remaining.length > chunkSize) {
    let splitAt = remaining.lastIndexOf('\n', chunkSize);
    if (splitAt < chunkSize * 0.5) {
      splitAt = chunkSize;
    }
    chunks.push(remaining.slice(0, splitAt).trimEnd());
    remaining = remaining.slice(splitAt).trimStart();
  }
  if (remaining) chunks.push(remaining);
  return chunks;
}

function isAuthorized(sock, msg) {
  const remoteJid = msg.key.remoteJid;
  if (!remoteJid || remoteJid === 'status@broadcast' || remoteJid.endsWith('@g.us')) {
    return false;
  }

  const ownPhoneJid = sock.user?.id ? jidNormalizedUser(sock.user.id) : '';
  const ownLid = sock.user?.lid ? jidNormalizedUser(sock.user.lid) : '';
  const normalizedRemote = jidNormalizedUser(remoteJid);
  const remoteAlt = msg.key.remoteJidAlt ? jidNormalizedUser(msg.key.remoteJidAlt) : '';

  if (msg.key.fromMe) {
    if (!ALLOW_SELF_CHAT) return false;
    return (
      (ownPhoneJid && (normalizedRemote === ownPhoneJid || remoteAlt === ownPhoneJid)) ||
      (ownLid && normalizedRemote === ownLid)
    );
  }

  if (ALLOWED_NUMBERS.length === 0) {
    return false;
  }

  const candidates = [extractPhoneDigits(remoteJid), extractPhoneDigits(remoteAlt)].filter(Boolean);
  return candidates.some((num) => ALLOWED_NUMBERS.includes(num));
}

function rememberSentId(sent) {
  if (sent?.key?.id) {
    sentMessageIds.add(sent.key.id);
    if (sentMessageIds.size > 500) {
      const oldest = sentMessageIds.values().next().value;
      sentMessageIds.delete(oldest);
    }
  }
}

async function sendTrackedReply(sock, jid, text, quotedMsg) {
  const parts = splitMessage(text);
  for (let i = 0; i < parts.length; i += 1) {
    const options = i === 0 && quotedMsg ? { quoted: quotedMsg } : {};
    const markedText = `${BOT_ZERO_WIDTH_MARKER}${parts[i]}`;
    const sent = await sock.sendMessage(jid, { text: markedText }, options);
    rememberSentId(sent);
  }
}

async function sendTrackedAttachments(sock, jid, attachments, quotedMsg) {
  const skippedNotes = [];
  let sentCount = 0;

  for (const att of attachments) {
    if (!att?.path || !fs.existsSync(att.path)) continue;
    const stat = fs.statSync(att.path);
    const fileName = att.fileName || path.basename(att.path);

    if (stat.size > MAX_OUTBOUND_MEDIA_BYTES) {
      const sizeMb = (stat.size / (1024 * 1024)).toFixed(1);
      skippedNotes.push(`• \`${fileName}\` (${sizeMb} MB — tersimpan di \`${att.path}\`)`);
      continue;
    }

    if (sentCount >= MAX_OUTBOUND_FILES) {
      skippedNotes.push(`• \`${fileName}\` (batas ${MAX_OUTBOUND_FILES} file/chat — tersimpan di \`${att.path}\`)`);
      continue;
    }

    const buffer = fs.readFileSync(att.path);
    const mime = att.mimeType || 'application/octet-stream';

    let sent;
    if (mime.startsWith('image/')) {
      sent = await sock.sendMessage(
        jid,
        { image: buffer, caption: `${BOT_ZERO_WIDTH_MARKER}${fileName}` },
        quotedMsg ? { quoted: quotedMsg } : {}
      );
    } else if (mime.startsWith('video/')) {
      sent = await sock.sendMessage(
        jid,
        { video: buffer, caption: `${BOT_ZERO_WIDTH_MARKER}${fileName}` },
        quotedMsg ? { quoted: quotedMsg } : {}
      );
    } else if (mime.startsWith('audio/')) {
      sent = await sock.sendMessage(
        jid,
        { audio: buffer, mimetype: mime, ptt: false },
        quotedMsg ? { quoted: quotedMsg } : {}
      );
    } else {
      sent = await sock.sendMessage(
        jid,
        { document: buffer, mimetype: mime, fileName },
        quotedMsg ? { quoted: quotedMsg } : {}
      );
    }
    rememberSentId(sent);
    sentCount += 1;
  }

  if (skippedNotes.length > 0) {
    await sendTrackedReply(
      sock,
      jid,
      `ℹ️ *File hasil tersimpan di PC (tidak dikirim via WA karena ukuran/jumlah):*\n${skippedNotes.slice(0, 15).join('\n')}`,
      quotedMsg
    );
  }
}

async function sendReaction(sock, jid, msgKey, emoji) {
  try {
    const sent = await sock.sendMessage(jid, { react: { text: emoji, key: msgKey } });
    rememberSentId(sent);
  } catch {
    // Ignore reaction errors on unsupported clients
  }
}

function helpText() {
  return [
    `*${BOT_NAME} (Antigravity WhatsApp Bot)*`,
    `Kirim teks, gambar/screenshot, voice note/audio, video pendek, atau dokumen untuk dikerjakan oleh ${BOT_NAME} di PC kamu.`,
    '',
    '*Perintah Bot:*',
    '• `/help` — Daftar perintah ini',
    '• `/status` — Cek kondisi, model, browser MCP, & workspace aktif',
    '• `/jobs` — Cek daftar tugas background yang sedang berjalan',
    '• `/projects` — Daftar folder project di PC kamu',
    '• `/memory` — Lihat catatan Second Brain bersama',
    '• `/ws <path>` — Pindah workspace utama ke folder tertentu',
    '• `/model <nama>` — Ganti model (mis. `/model gemini-3.5-flash-lite`)',
    '• `/backend <gemini|openai>` — Ganti backend API',
    '• `/new [perintah]` atau `/reset` — Hentikan tugas aktif & mulai sesi baru',
    '• `/stop` — Hentikan tugas yang sedang berjalan',
  ].join('\n');
}

async function executeQueuedTask(sock, remoteJid, msg, payload) {
  await sendReaction(sock, remoteJid, msg.key, '⏳');
  await sock.sendPresenceUpdate('composing', remoteJid).catch(() => {});

  const presenceTimer = setInterval(() => {
    sock.sendPresenceUpdate('composing', remoteJid).catch(() => {});
  }, 10_000);

  const slowNoticeTimer = setTimeout(() => {
    sendTrackedReply(
      sock,
      remoteJid,
      '⏳ Masih dikerjakan di PC (butuh waktu lebih lama karena membaca file/project atau browser). Kirim `/stop` atau `/new` jika ingin membatalkan.',
      msg
    ).catch(() => {});
  }, 15_000);

  try {
    const res = await agentClient.request(payload);
    clearTimeout(slowNoticeTimer);
    clearInterval(presenceTimer);

    if (res.ok) {
      await sendReaction(sock, remoteJid, msg.key, '✅');
      await sendTrackedReply(sock, remoteJid, res.reply, msg);
      if (Array.isArray(res.attachments) && res.attachments.length > 0) {
        await sendTrackedAttachments(sock, remoteJid, res.attachments, msg);
      }
      logLine('INFO', `Replied to ${remoteJid} (${res.reply.length} chars)`);
    } else {
      await sendReaction(sock, remoteJid, msg.key, '❌');
      await sendTrackedReply(sock, remoteJid, `❌ *Error:* ${res.error}`, msg);
      logLine('ERROR', `Worker error: ${res.error}`);
    }
  } catch (err) {
    clearTimeout(slowNoticeTimer);
    clearInterval(presenceTimer);
    await sendReaction(sock, remoteJid, msg.key, '❌');
    logLine('ERROR', `Failed processing command: ${err.message}`);
    await sendTrackedReply(sock, remoteJid, `❌ *Info:* ${err.message}`, msg);
  } finally {
    await sock.sendPresenceUpdate('paused', remoteJid).catch(() => {});
  }
}

async function handleIncomingMessage(sock, msg) {
  if (!msg.message || !msg.key?.id) return;
  if (sentMessageIds.has(msg.key.id)) return;

  const msgTs = toUnixSeconds(msg.messageTimestamp);
  if (msgTs > 0 && msgTs < BOT_START_EPOCH_SEC) {
    return;
  }

  const text = extractMessageText(msg);
  if (text.startsWith(BOT_ZERO_WIDTH_MARKER)) return;

  const m = unwrapMessageContent(msg.message);
  const hasSupportedMedia = Boolean(
    m?.imageMessage ||
      m?.documentMessage ||
      m?.audioMessage ||
      m?.videoMessage ||
      m?.ptvMessage
  );
  if (!text && !hasSupportedMedia) return;

  if (!isAuthorized(sock, msg)) {
    const senderInfo = msg.key.remoteJidAlt || msg.key.remoteJid;
    logLine('WARN', `Ignored unauthorized message from ${senderInfo} (fromMe=${msg.key.fromMe})`);
    return;
  }

  const remoteJid = msg.key.remoteJid;
  logLine('INFO', `Command from ${remoteJid}: ${text ? text.slice(0, 120) : '[media]'}`);

  if (text === '/help' || text === '/start') {
    await sendTrackedReply(sock, remoteJid, helpText(), msg);
    return;
  }

  // Immediate read-only commands bypass the active chat queue.
  if (text === '/status' || text === '/projects' || text === '/memory' || text === '/jobs') {
    const type = text.slice(1);
    try {
      const res = await agentClient.requestImmediate({ type });
      const reply = res.ok ? res.reply : `❌ *Error:* ${res.error}`;
      await sendTrackedReply(sock, remoteJid, reply, msg);
    } catch (err) {
      await sendTrackedReply(sock, remoteJid, `❌ *Bridge Error:* ${err.message}`, msg);
    }
    return;
  }

  // Immediate abort/reset commands force-restart a busy/stuck worker right away.
  if (text === '/stop' || text === '/cancel') {
    const existing = pendingBatches.get(remoteJid);
    if (existing) {
      clearTimeout(existing.timer);
      pendingBatches.delete(remoteJid);
    }
    await sendReaction(sock, remoteJid, msg.key, '🛑');
    await agentClient.abortAndRestart();
    await sendTrackedReply(sock, remoteJid, '🛑 Tugas aktif dihentikan dan worker siap menerima perintah baru.', msg);
    return;
  }

  if (text === '/new' || text === '/reset' || text.startsWith('/new ') || text.startsWith('/reset ')) {
    const existing = pendingBatches.get(remoteJid);
    if (existing) {
      clearTimeout(existing.timer);
      pendingBatches.delete(remoteJid);
    }
    const spaceIdx = text.indexOf(' ');
    const followUpPrompt = spaceIdx > 0 ? text.slice(spaceIdx + 1).trim() : '';
    await sendReaction(sock, remoteJid, msg.key, '🔄');

    if (agentClient.isBusy()) {
      await agentClient.abortAndRestart();
    } else {
      await agentClient.requestImmediate({ type: 'reset' });
    }

    if (!followUpPrompt && !hasSupportedMedia) {
      await sendTrackedReply(sock, remoteJid, '🔄 Sesi baru dimulai. Silakan kirim perintah berikutnya.', msg);
      return;
    }

    const attachments = hasSupportedMedia ? await extractInboundAttachments(sock, msg) : [];
    await executeQueuedTask(sock, remoteJid, msg, {
      type: 'chat',
      chatId: remoteJid,
      text: followUpPrompt,
      attachments,
    });
    return;
  }

  let payload;
  try {
    if (text.startsWith('/ws ')) {
      payload = { type: 'set_workspace', workspace: text.slice(4).trim() };
    } else if (text === '/ws') {
      await sendTrackedReply(sock, remoteJid, 'Format: `/ws C:\\path\\ke\\folder`', msg);
      return;
    } else if (text.startsWith('/model ')) {
      payload = { type: 'set_model', model: text.slice(7).trim() };
    } else if (text.startsWith('/backend ')) {
      payload = { type: 'set_backend', backend: text.slice(9).trim() };
    } else {
      const attachments = hasSupportedMedia ? await extractInboundAttachments(sock, msg) : [];
      enqueueChatBatch(sock, remoteJid, msg, text, attachments);
      return;
    }
  } catch (err) {
    await sendReaction(sock, remoteJid, msg.key, '❌');
    await sendTrackedReply(sock, remoteJid, `❌ ${err.message}`, msg);
    return;
  }

  await executeQueuedTask(sock, remoteJid, msg, payload);
}

/**
 * Coalesces rapid consecutive messages (e.g. forwarded file + Drive link + text)
 * within MESSAGE_BATCH_MS into one single agent turn.
 */
function enqueueChatBatch(sock, remoteJid, msg, text, attachments) {
  sendReaction(sock, remoteJid, msg.key, '⏳').catch(() => {});

  let batch = pendingBatches.get(remoteJid);
  if (!batch) {
    batch = {
      texts: [],
      attachments: [],
      lastMsg: msg,
      timer: null,
    };
    pendingBatches.set(remoteJid, batch);
  }

  if (text) batch.texts.push(text);
  if (attachments?.length) batch.attachments.push(...attachments);
  batch.lastMsg = msg;

  if (batch.timer) clearTimeout(batch.timer);
  batch.timer = setTimeout(() => {
    pendingBatches.delete(remoteJid);
    const mergedText = batch.texts.join('\n').trim();
    executeQueuedTask(sock, remoteJid, batch.lastMsg, {
      type: 'chat',
      chatId: remoteJid,
      text: mergedText,
      attachments: batch.attachments,
    }).catch((err) => {
      logLine('ERROR', `Batch execution error: ${err.message}`);
    });
  }, MESSAGE_BATCH_MS);
}

async function startBot() {
  if (ALLOWED_NUMBERS.length === 0 && !ALLOW_SELF_CHAT) {
    logLine('WARN', 'ALLOWED_NUMBERS kosong dan ALLOW_SELF_CHAT=false. Semua pesan akan ditolak.');
  } else if (ALLOWED_NUMBERS.length === 0) {
    logLine('INFO', 'ALLOWED_NUMBERS kosong — hanya chat ke diri sendiri ("Message Yourself") yang diizinkan.');
  } else {
    logLine('INFO', `Whitelist nomor aktif: ${ALLOWED_NUMBERS.join(', ')}`);
  }

  await agentClient.start();

  const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
  const { version } = await fetchLatestBaileysVersion();

  const sock = makeWASocket({
    version,
    auth: state,
    logger: pino({ level: 'silent' }),
    markOnlineOnConnect: false,
  });

  agentClient.removeAllListeners('notify');
  agentClient.on('notify', async (ev) => {
    try {
      if (!ev?.chatId) return;
      if (ev.text) {
        await sendTrackedReply(sock, ev.chatId, ev.text);
      }
      if (Array.isArray(ev.attachments) && ev.attachments.length > 0) {
        await sendTrackedAttachments(sock, ev.chatId, ev.attachments);
      }
    } catch (err) {
      logLine('ERROR', `Proactive notify send failed: ${err.message}`);
    }
  });

  sock.ev.on('creds.update', saveCreds);

  sock.ev.on('connection.update', (update) => {
    const { connection, lastDisconnect, qr } = update;

    if (qr) {
      console.log('\n[wa] Scan QR code berikut lewat WhatsApp (Perangkat Tertaut / Linked Devices):\n');
      qrcode.generate(qr, { small: true });
    }

    if (connection === 'open') {
      logLine('INFO', `Terhubung ke WhatsApp sebagai: ${sock.user?.id || 'unknown'}`);
    }

    if (connection === 'close') {
      const statusCode = lastDisconnect?.error?.output?.statusCode;
      const shouldReconnect = statusCode !== DisconnectReason.loggedOut;
      logLine('WARN', `Koneksi terputus (code=${statusCode}). Reconnect=${shouldReconnect}`);
      if (shouldReconnect) {
        setTimeout(() => {
          startBot().catch((err) => logLine('ERROR', `Reconnect error: ${err.message}`));
        }, 3000);
      } else {
        logLine('WARN', 'Sesi logout. Hapus folder auth_info_baileys lalu jalankan ulang untuk scan QR baru.');
      }
    }
  });

  sock.ev.on('messages.upsert', async ({ messages, type }) => {
    if (type !== 'notify') return;
    for (const msg of messages) {
      handleIncomingMessage(sock, msg).catch((err) => {
        logLine('ERROR', `Unhandled message error: ${err.message}`);
      });
    }
  });
}

process.on('SIGINT', () => {
  console.log('\n[bridge] Shutting down...');
  agentClient.stop();
  process.exit(0);
});

startBot().catch((err) => {
  logLine('ERROR', `Fatal startup error: ${err.message}`);
  agentClient.stop();
  process.exit(1);
});
