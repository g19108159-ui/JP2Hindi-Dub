/**
 * Backend integration tests: real Express app, real PostgreSQL, real HTTP.
 *
 *   npm test            (from backend/, needs a running postgres and .env)
 *
 * The suite runs against JP2H_TEST_DATABASE_URL (defaults to the dev database
 * with a "_test" suffix) and truncates it between runs, so it never touches
 * production data.
 */

import assert from 'node:assert/strict';
import { after, before, beforeEach, describe, it } from 'node:test';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { randomUUID } from 'node:crypto';
import http from 'node:http';
import pg from 'pg';

const TEST_DB_URL =
  process.env.JP2H_TEST_DATABASE_URL ||
  (process.env.DATABASE_URL || 'postgresql://jp2h:jp2h_dev_pw@127.0.0.1:5432/jp2h').replace(/(\/[^/]+)$/, '$1_test');

process.env.DATABASE_URL = TEST_DB_URL;
process.env.STORAGE_ROOT = fs.mkdtempSync(path.join(os.tmpdir(), 'jp2h-test-storage-'));
process.env.ADMIN_TOKEN = process.env.ADMIN_TOKEN || 'test-admin-token';
process.env.WORKER_TOKEN = process.env.WORKER_TOKEN || 'test-worker-token';
process.env.JP2H_SECRET = process.env.JP2H_SECRET || 'test-secret';
process.env.PUBLIC_BASE_URL = process.env.PUBLIC_BASE_URL || 'http://127.0.0.1:0';

async function ensureDatabase() {
  const admin = new pg.Client({ connectionString: TEST_DB_URL.replace(/\/[^/]+$/, '/postgres') });
  await admin.connect();
  const name = TEST_DB_URL.split('/').pop();
  const { rows } = await admin.query('SELECT 1 FROM pg_database WHERE datname = $1', [name]);
  if (rows.length === 0) await admin.query(`CREATE DATABASE "${name}"`);
  await admin.end();
}

const { createApp } = await import('../src/server.js');
const { migrate, query } = await import('../src/db.js');
const { encryptSecret } = await import('../src/crypto.js');

let server;
let base;

async function api(pathname, options = {}) {
  const response = await fetch(`${base}${pathname}`, options);
  const text = await response.text();
  let body = null;
  try {
    body = text ? JSON.parse(text) : null;
  } catch {
    body = text;
  }
  return { status: response.status, body, headers: response.headers };
}

function rawRequest(pathname, headers) {
  const url = new URL(`${base}${pathname}`);
  return new Promise((resolve, reject) => {
    const req = http.request(
      { hostname: url.hostname, port: url.port, path: url.pathname, method: 'POST', headers },
      (res) => {
        let text = '';
        res.setEncoding('utf8');
        res.on('data', (chunk) => {
          text += chunk;
        });
        res.on('end', () => resolve({ status: res.statusCode, text }));
      },
    );
    req.on('error', reject);
    req.end('x');
  });
}

function jsonHeaders(extra = {}) {
  return { 'Content-Type': 'application/json', ...extra };
}

function workerHeaders(workerId, token) {
  return jsonHeaders({ 'X-Worker-Id': workerId, Authorization: `Bearer ${token}` });
}

async function registerWorker(id, { provider = 'colab1', priority = 10, token = 'token-' + id } = {}) {
  const response = await api('/api/admin/workers', {
    method: 'POST',
    headers: jsonHeaders({ Authorization: `Bearer ${process.env.ADMIN_TOKEN}` }),
    body: JSON.stringify({
      id,
      name: id,
      provider,
      base_url: 'http://127.0.0.1:9',
      token,
      priority,
    }),
  });
  assert.equal(response.status, 201, JSON.stringify(response.body));
  return response.body.worker;
}

async function markOnline(workerId) {
  await query("UPDATE workers SET status = 'online', last_heartbeat = now() WHERE id = $1", [workerId]);
}

function fakeVideo(name = 'sample.mp4') {
  const file = path.join(os.tmpdir(), `${randomUUID()}-${name}`);
  // 4 KiB of bytes: enough to pass the size validation, never decoded here.
  fs.writeFileSync(file, Buffer.alloc(4096, 7));
  return file;
}

async function uploadJob({ maxSpeakers = 3 } = {}) {
  const file = fakeVideo();
  const form = new FormData();
  form.append('video', new Blob([fs.readFileSync(file)], { type: 'video/mp4' }), 'sample.mp4');
  form.append('max_speakers', String(maxSpeakers));
  const response = await api('/api/jobs', { method: 'POST', body: form });
  fs.rmSync(file, { force: true });
  return response;
}

before(async () => {
  await ensureDatabase();
  await migrate();
  server = createApp().listen(0, '127.0.0.1');
  await new Promise((resolve) => server.once('listening', resolve));
  base = `http://127.0.0.1:${server.address().port}`;
});

beforeEach(async () => {
  await query('TRUNCATE jobs, job_events, workers RESTART IDENTITY CASCADE');
});

after(async () => {
  await query('TRUNCATE jobs, job_events, workers RESTART IDENTITY CASCADE');
  if (server) await new Promise((resolve) => server.close(resolve));
});

describe('public API', () => {
  it('reports health with provider priorities', async () => {
    const { status, body } = await api('/api/health');
    assert.equal(status, 200);
    assert.equal(body.ok, true);
    assert.ok(body.providers.colab1 < body.providers.colab2);
    assert.ok(body.providers.colab2 < body.providers.kaggle);
  });

  it('rejects an upload without a file', async () => {
    const form = new FormData();
    form.append('max_speakers', '2');
    const { status, body } = await api('/api/jobs', { method: 'POST', body: form });
    assert.equal(status, 400);
    assert.match(body.error, /video/i);
  });

  it('rejects an unsupported extension', async () => {
    const form = new FormData();
    form.append('video', new Blob([Buffer.alloc(4096)], { type: 'text/plain' }), 'notes.txt');
    const { status } = await api('/api/jobs', { method: 'POST', body: form });
    assert.equal(status, 400);
  });

  it('accepts a Japanese video and returns a queued job', async () => {
    const { status, body } = await uploadJob();
    assert.equal(status, 201, JSON.stringify(body));
    assert.equal(body.job.status, 'queued');
    assert.equal(body.job.downloads.video, null);
    const fetched = await api(`/api/jobs/${body.job.id}`);
    assert.equal(fetched.status, 200);
    assert.equal(fetched.body.job.id, body.job.id);
  });

  it('returns 404 for an unknown job and refuses early downloads', async () => {
    const missing = await api('/api/jobs/00000000-0000-0000-0000-000000000000');
    assert.equal(missing.status, 404);
    const { body } = await uploadJob();
    const download = await api(`/api/jobs/${body.job.id}/download/srt`);
    assert.ok([404, 409].includes(download.status), `unexpected ${download.status}`);
  });

  it('answers a rejected upload with JSON instead of dropping the connection', async () => {
    const tooBig = await rawRequest('/api/jobs', {
      'Content-Type': 'multipart/form-data; boundary=x',
      'Content-Length': '700000000',
    });
    assert.equal(tooBig.status, 413, tooBig.text);
    assert.match(JSON.parse(tooBig.text).error, /upload too large/);

    const form = new FormData();
    form.append('video', new Blob([Buffer.alloc(4096, 1)], { type: 'text/plain' }), 'clip.txt');
    const badExt = await api('/api/jobs', { method: 'POST', body: form });
    assert.equal(badExt.status, 400, JSON.stringify(badExt.body));
    assert.match(badExt.body.error, /unsupported file extension/);
  });

  it('streams a multi-megabyte upload to disk and queues it', async () => {
    const file = fakeVideo('large.mp4');
    fs.writeFileSync(file, Buffer.alloc(6 * 1024 * 1024, 3));
    const form = new FormData();
    form.append('video', new Blob([fs.readFileSync(file)], { type: 'video/mp4' }), 'large.mp4');
    const response = await api('/api/jobs', { method: 'POST', body: form });
    fs.rmSync(file, { force: true });
    assert.equal(response.status, 201, JSON.stringify(response.body));
    assert.equal(response.body.job.status, 'queued');
    const { rows } = await query('SELECT input_path FROM jobs WHERE id = $1', [response.body.job.id]);
    assert.ok(fs.existsSync(rows[0].input_path), 'upload was not written to storage');
    assert.ok(fs.statSync(rows[0].input_path).size >= 6 * 1024 * 1024);
  });

  it('lets the uploader cancel a queued job', async () => {
    const { body } = await uploadJob();
    const cancelled = await api(`/api/jobs/${body.job.id}`, { method: 'DELETE' });
    assert.equal(cancelled.status, 200);
    const after = await api(`/api/jobs/${body.job.id}`);
    assert.equal(after.body.job.status, 'cancelled');
  });
});

describe('worker auth', () => {
  it('requires the admin token to register a worker', async () => {
    const unauth = await api('/api/admin/workers', {
      method: 'POST',
      headers: jsonHeaders(),
      body: JSON.stringify({ id: 'x', provider: 'colab1' }),
    });
    assert.equal(unauth.status, 401);
  });

  it('never stores the worker token in clear text', async () => {
    await registerWorker('colab-1', { token: 'super-secret-token' });
    const { rows } = await query('SELECT token_encrypted FROM workers WHERE id = $1', ['colab-1']);
    assert.ok(rows[0].token_encrypted.startsWith('v1:'));
    assert.ok(!rows[0].token_encrypted.includes('super-secret-token'));
    assert.equal(encryptSecret('super-secret-token') !== rows[0].token_encrypted, true);
  });

  it('rejects claim calls with a wrong token', async () => {
    await registerWorker('colab-1', { token: 'right-token' });
    await markOnline('colab-1');
    const bad = await api('/internal/queue/claim', {
      method: 'POST',
      headers: workerHeaders('colab-1', 'wrong-token'),
      body: JSON.stringify({ worker_id: 'colab-1' }),
    });
    assert.equal(bad.status, 403);
    const good = await api('/internal/queue/claim', {
      method: 'POST',
      headers: workerHeaders('colab-1', 'right-token'),
      body: JSON.stringify({ worker_id: 'colab-1' }),
    });
    assert.equal(good.status, 204);
  });
});

describe('scheduler and job lifecycle', () => {
  it('only hands work to the highest-priority online worker', async () => {
    await registerWorker('colab-1', { provider: 'colab1', priority: 10, token: 't1' });
    await registerWorker('colab-2', { provider: 'colab2', priority: 20, token: 't2' });
    await markOnline('colab-2');
    const { body } = await uploadJob();

    const second = await api('/internal/queue/claim', {
      method: 'POST',
      headers: workerHeaders('colab-2', 't2'),
      body: JSON.stringify({ worker_id: 'colab-2' }),
    });
    assert.equal(second.status, 200, 'the only online worker must pick the job up');
    assert.equal(second.body.job.id, body.job.id);
    assert.match(second.body.job.input_url, /\/internal\/jobs\/.+\/input$/);

    await markOnline('colab-1');
    const { body: body2 } = await uploadJob();
    const preferred = await api('/internal/queue/claim', {
      method: 'POST',
      headers: workerHeaders('colab-1', 't1'),
      body: JSON.stringify({ worker_id: 'colab-1' }),
    });
    assert.equal(preferred.status, 200);
    assert.equal(preferred.body.job.id, body2.job.id);
  });

  it('refuses work for a worker that is offline', async () => {
    await registerWorker('colab-1', { token: 't1' });
    await uploadJob();
    const claim = await api('/internal/queue/claim', {
      method: 'POST',
      headers: workerHeaders('colab-1', 't1'),
      body: JSON.stringify({ worker_id: 'colab-1' }),
    });
    assert.equal(claim.status, 204);
  });

  it('tracks progress, checkpoints and completion', async () => {
    await registerWorker('colab-1', { token: 't1' });
    await markOnline('colab-1');
    const { body } = await uploadJob();
    const jobId = body.job.id;
    const claim = await api('/internal/queue/claim', {
      method: 'POST',
      headers: workerHeaders('colab-1', 't1'),
      body: JSON.stringify({ worker_id: 'colab-1' }),
    });
    assert.equal(claim.status, 200);

    const progress = await api(`/internal/jobs/${jobId}/progress`, {
      method: 'POST',
      headers: workerHeaders('colab-1', 't1'),
      body: JSON.stringify({ stage: 'transcribe', progress: 0.4, message: 'transcribing' }),
    });
    assert.equal(progress.status, 200);
    const midway = await api(`/api/jobs/${jobId}`);
    assert.equal(midway.body.job.status, 'processing');
    assert.equal(midway.body.job.stage, 'transcribe');

    const checkpoint = await api(`/internal/jobs/${jobId}/checkpoint`, {
      method: 'POST',
      headers: workerHeaders('colab-1', 't1'),
      body: JSON.stringify({ stage: 'transcribe', checkpoint: { stages: { transcribe: { lines: 3 } } } }),
    });
    assert.equal(checkpoint.status, 200);
    const { rows } = await query('SELECT checkpoint FROM jobs WHERE id = $1', [jobId]);
    assert.deepEqual(rows[0].checkpoint.stages.transcribe, { lines: 3 });

    const form = new FormData();
    form.append('video', new Blob([Buffer.alloc(2048, 1)], { type: 'video/mp4' }), 'dubbed.mp4');
    form.append('srt', new Blob(['1\n00:00:00,000 --> 00:00:01,000\nनमस्ते\n'], { type: 'text/plain' }), 'hindi.srt');
    form.append('segments', JSON.stringify([{ index: 0, speaker: 'S01', text_hi: 'नमस्ते' }]));
    form.append('speakers', JSON.stringify({ S01: { voice: 'hi-male-pratham' } }));
    form.append('metrics', JSON.stringify({ render: { duration: 12.5 } }));
    const complete = await api(`/internal/jobs/${jobId}/complete`, {
      method: 'POST',
      headers: { 'X-Worker-Id': 'colab-1', Authorization: 'Bearer t1' },
      body: form,
    });
    assert.equal(complete.status, 200, JSON.stringify(complete.body));

    const done = await api(`/api/jobs/${jobId}`);
    assert.equal(done.body.job.status, 'completed');
    assert.ok(done.body.job.downloads.video);
    assert.ok(done.body.job.downloads.srt);
    const srt = await fetch(`${base}${done.body.job.downloads.srt}`);
    assert.equal(srt.status, 200);
    assert.match(await srt.text(), /नमस्ते/);
  });

  it('requeues a failed job and keeps the checkpoint for the next worker', async () => {
    await registerWorker('colab-1', { token: 't1' });
    await markOnline('colab-1');
    const { body } = await uploadJob();
    const jobId = body.job.id;
    await api('/internal/queue/claim', {
      method: 'POST',
      headers: workerHeaders('colab-1', 't1'),
      body: JSON.stringify({ worker_id: 'colab-1' }),
    });
    await api(`/internal/jobs/${jobId}/checkpoint`, {
      method: 'POST',
      headers: workerHeaders('colab-1', 't1'),
      body: JSON.stringify({ stage: 'diarize', checkpoint: { stages: { ingest: { duration: 12 } } } }),
    });
    const failed = await api(`/internal/jobs/${jobId}/fail`, {
      method: 'POST',
      headers: workerHeaders('colab-1', 't1'),
      body: JSON.stringify({ error: 'CUDA OOM', retryable: true, resume_stage: 'diarize' }),
    });
    assert.equal(failed.status, 200);
    assert.equal(failed.body.retried, true);
    const job = await api(`/api/jobs/${jobId}`);
    assert.equal(job.body.job.status, 'queued');
    assert.equal(job.body.job.attempts, 1);

    // colab-1 died mid-job; colab-2 must take over the same job
    await query("UPDATE workers SET status = 'offline' WHERE id = 'colab-1'");
    await registerWorker('colab-2', { provider: 'colab2', priority: 20, token: 't2' });
    await markOnline('colab-2');
    const claim = await api('/internal/queue/claim', {
      method: 'POST',
      headers: workerHeaders('colab-2', 't2'),
      body: JSON.stringify({ worker_id: 'colab-2' }),
    });
    assert.equal(claim.status, 200);
    assert.equal(claim.body.job.id, jobId);
    assert.deepEqual(claim.body.job.checkpoint.stages.ingest, { duration: 12 });
  });

  it('marks a job failed after the retry budget is exhausted', async () => {
    await registerWorker('colab-1', { token: 't1' });
    await markOnline('colab-1');
    const { body } = await uploadJob();
    const jobId = body.job.id;
    await query('UPDATE jobs SET attempts = max_attempts - 1 WHERE id = $1', [jobId]);
    await api('/internal/queue/claim', {
      method: 'POST',
      headers: workerHeaders('colab-1', 't1'),
      body: JSON.stringify({ worker_id: 'colab-1' }),
    });
    await api(`/internal/jobs/${jobId}/fail`, {
      method: 'POST',
      headers: workerHeaders('colab-1', 't1'),
      body: JSON.stringify({ error: 'ffmpeg exploded', retryable: true }),
    });
    const job = await api(`/api/jobs/${jobId}`);
    assert.equal(job.body.job.status, 'failed');
    assert.match(job.body.job.error, /ffmpeg/);
  });

  it('reports worker health through the admin API', async () => {
    await registerWorker('kaggle-1', { provider: 'kaggle', priority: 30, token: 't3' });
    await markOnline('kaggle-1');
    const list = await api('/api/admin/workers', {
      headers: { Authorization: `Bearer ${process.env.ADMIN_TOKEN}` },
    });
    assert.equal(list.status, 200);
    const worker = list.body.workers.find((item) => item.id === 'kaggle-1');
    assert.equal(worker.status, 'online');
    assert.equal(worker.provider, 'kaggle');
    assert.equal(worker.hasToken, true);
    assert.equal(worker.token, undefined, 'token must never leak through the API');

    const stats = await api('/api/admin/stats', {
      headers: { Authorization: `Bearer ${process.env.ADMIN_TOKEN}` },
    });
    assert.equal(stats.status, 200);
    assert.ok(Array.isArray(stats.body.jobs));
    assert.ok(Array.isArray(stats.body.workers));
    assert.ok(Array.isArray(stats.body.recent));
  });
});
