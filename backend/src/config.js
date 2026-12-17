import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

const root = path.resolve(import.meta.dirname, '../..');

function int(value, fallback) {
  const parsed = Number.parseInt(value ?? '', 10);
  return Number.isFinite(parsed) ? parsed : fallback;
}

function bool(value, fallback) {
  if (value === undefined) return fallback;
  return ['1', 'true', 'yes', 'on'].includes(String(value).toLowerCase());
}

export const config = {
  port: int(process.env.PORT, 8080),
  host: process.env.HOST || '0.0.0.0',
  nodeEnv: process.env.NODE_ENV || 'development',
  databaseUrl:
    process.env.DATABASE_URL ||
    'postgresql://jp2h:jp2h_dev_pw@127.0.0.1:5432/jp2h',
  storageRoot: path.resolve(process.env.STORAGE_ROOT || path.join(root, 'storage')),
  maxUploadBytes: int(process.env.MAX_UPLOAD_BYTES, 512 * 1024 * 1024),
  maxBgmBytes: int(process.env.MAX_BGM_BYTES, 64 * 1024 * 1024),
  allowedVideoMime: new Set([
    'video/mp4',
    'video/quicktime',
    'video/webm',
    'video/x-matroska',
    'video/ogg',
    'application/ogg',
    'video/mpeg',
    'video/x-msvideo',
  ]),
  allowedVideoExt: new Set(['.mp4', '.mov', '.webm', '.mkv', '.ogv', '.avi', '.m4v', '.ogg']),
  allowedAudioExt: new Set(['.mp3', '.wav', '.m4a', '.aac', '.ogg', '.flac', '.opus']),
  allowedAudioMime: new Set([
    'audio/mpeg',
    'audio/wav',
    'audio/x-wav',
    'audio/mp4',
    'audio/aac',
    'audio/ogg',
    'audio/flac',
    'audio/opus',
  ]),
  // Worker tokens are encrypted with this key (AES-256-GCM). Rotating it
  // invalidates stored tokens, so keep it stable in production.
  secret: process.env.JP2H_SECRET || crypto.createHash('sha256').update('jp2h-dev-secret').digest('hex'),
  adminToken: process.env.ADMIN_TOKEN || '',
  sharedWorkerToken: process.env.WORKER_TOKEN || '',
  leaseSeconds: int(process.env.LEASE_SECONDS, 120),
  workerOfflineSeconds: int(process.env.WORKER_OFFLINE_SECONDS, 45),
  schedulerIntervalMs: int(process.env.SCHEDULER_INTERVAL_MS, 3000),
  // Large uploads on slow mobile links need minutes, not Node's default 300 s.
  requestTimeoutMs: int(process.env.REQUEST_TIMEOUT_MS, 30 * 60 * 1000),
  headersTimeoutMs: int(process.env.HEADERS_TIMEOUT_MS, 65 * 1000),
  // Must stay above the reverse proxy keep-alive so the proxy closes idle
  // connections first; otherwise a pooled connection dies under the browser.
  keepAliveTimeoutMs: int(process.env.KEEP_ALIVE_TIMEOUT_MS, 75 * 1000),
  healthProbeIntervalMs: int(process.env.HEALTH_PROBE_INTERVAL_MS, 20000),
  jobMaxAttempts: int(process.env.JOB_MAX_ATTEMPTS, 5),
  publicBaseUrl: process.env.PUBLIC_BASE_URL || '',
  // number of reverse proxies in front of the app; keeps rate limiting honest
  trustProxy: int(process.env.TRUST_PROXY, 1),
  corsOrigins: (process.env.CORS_ORIGINS || '')
    .split(',')
    .map((value) => value.trim())
    .filter(Boolean),
  autoRegisterWorkers: bool(process.env.AUTO_REGISTER_WORKERS, true),
  providerPriorities: {
    colab1: int(process.env.PRIORITY_COLAB1, 10),
    colab2: int(process.env.PRIORITY_COLAB2, 20),
    kaggle: int(process.env.PRIORITY_KAGGLE, 30),
    local: int(process.env.PRIORITY_LOCAL, 100),
  },
  defaultProviderPriority: int(process.env.PRIORITY_DEFAULT, 50),
};

export function providerPriority(provider) {
  return config.providerPriorities[provider] ?? config.defaultProviderPriority;
}

export function ensureStorage() {
  for (const sub of ['uploads', 'outputs', 'bgm', 'tmp']) {
    fs.mkdirSync(path.join(config.storageRoot, sub), { recursive: true });
  }
}
