import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { config } from './config.js';

export function safeFilename(name, fallbackExt = '') {
  const base = path.basename(String(name || 'upload'));
  const cleaned = base.replace(/[^\p{L}\p{N}._-]+/gu, '_').slice(0, 120);
  const ext = path.extname(cleaned).toLowerCase();
  if (!cleaned || cleaned === '.' || cleaned === '..') return `upload${fallbackExt}`;
  return ext ? cleaned : `${cleaned}${fallbackExt}`;
}

export function uploadPath(jobId, filename) {
  const dir = path.join(config.storageRoot, 'uploads', jobId);
  fs.mkdirSync(dir, { recursive: true });
  return path.join(dir, safeFilename(filename, '.mp4'));
}

export function bgmPath(jobId, filename) {
  const dir = path.join(config.storageRoot, 'bgm', jobId);
  fs.mkdirSync(dir, { recursive: true });
  return path.join(dir, safeFilename(filename, '.mp3'));
}

export function outputDir(jobId) {
  const dir = path.join(config.storageRoot, 'outputs', jobId);
  fs.mkdirSync(dir, { recursive: true });
  return dir;
}

export function resolveOutput(jobId, filename) {
  const dir = outputDir(jobId);
  const target = path.resolve(dir, safeFilename(filename));
  if (!target.startsWith(path.resolve(dir) + path.sep)) {
    throw new Error('path traversal blocked');
  }
  return target;
}

export function fileExists(target) {
  try {
    return Boolean(target) && fs.statSync(target).size > 0;
  } catch {
    return false;
  }
}

export function writeTemp(prefix, buffer) {
  const dir = path.join(config.storageRoot, 'tmp');
  fs.mkdirSync(dir, { recursive: true });
  const target = path.join(dir, `${prefix}-${crypto.randomUUID()}`);
  fs.writeFileSync(target, buffer);
  return target;
}

export function removeQuietly(target) {
  try {
    fs.rmSync(target, { recursive: true, force: true });
  } catch {
    /* ignore */
  }
}
