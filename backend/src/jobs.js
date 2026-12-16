import crypto from 'node:crypto';
import { config } from './config.js';
import { query, withTransaction } from './db.js';
import { broker } from './events.js';

export const STATUS = {
  queued: 'queued',
  assigned: 'assigned',
  processing: 'processing',
  completed: 'completed',
  failed: 'failed',
  cancelled: 'cancelled',
};

const TERMINAL = new Set([STATUS.completed, STATUS.failed, STATUS.cancelled]);

export function isTerminal(status) {
  return TERMINAL.has(status);
}

export function publicJob(row) {
  if (!row) return null;
  const id = row.id;
  return {
    id,
    status: row.status,
    stage: row.stage,
    progress: Number(row.progress || 0),
    message: row.message || '',
    error: row.error || '',
    filename: row.original_filename,
    duration: row.duration ?? null,
    attempts: row.attempts,
    maxAttempts: row.max_attempts,
    worker: row.worker_id || null,
    createdAt: row.created_at,
    updatedAt: row.updated_at,
    startedAt: row.started_at,
    finishedAt: row.finished_at,
    speakers: row.speakers || null,
    segments: Array.isArray(row.segments) ? row.segments : null,
    metrics: row.metrics || null,
    downloads:
      row.status === STATUS.completed
        ? {
            video: row.output_video_path ? `/api/jobs/${id}/download/video` : null,
            srt: row.output_srt_path ? `/api/jobs/${id}/download/srt` : null,
            audio: row.output_audio_path ? `/api/jobs/${id}/download/audio` : null,
          }
        : { video: null, srt: null, audio: null },
  };
}

export async function createJob({ filename, inputPath, bgmPath, options }) {
  const id = crypto.randomUUID();
  const { rows } = await query(
    `INSERT INTO jobs (id, original_filename, input_path, bgm_path, options, max_attempts)
     VALUES ($1, $2, $3, $4, $5::jsonb, $6) RETURNING *`,
    [id, filename, inputPath, bgmPath || null, JSON.stringify(options || {}), config.jobMaxAttempts],
  );
  await addEvent(id, { stage: 'queued', message: 'job queued', progress: 0 });
  return rows[0];
}

export async function getJob(id) {
  const { rows } = await query('SELECT * FROM jobs WHERE id = $1', [id]);
  return rows[0] || null;
}

export async function listJobs(limit = 20) {
  const { rows } = await query('SELECT * FROM jobs ORDER BY created_at DESC LIMIT $1', [limit]);
  return rows;
}

export async function addEvent(jobId, { level = 'info', stage = '', message = '', progress = null, data = null }) {
  const { rows } = await query(
    `INSERT INTO job_events (job_id, level, stage, message, progress, data)
     VALUES ($1, $2, $3, $4, $5, $6::jsonb) RETURNING *`,
    [jobId, level, stage, message, progress, data ? JSON.stringify(data) : null],
  );
  const event = rows[0];
  broker.publish(jobId, event);
  return event;
}

export async function setProgress(jobId, { status, stage, progress, message, workerId, detail }) {
  const { rows } = await query(
    `UPDATE jobs SET
       status = COALESCE($2, status),
       stage = COALESCE($3, stage),
       progress = COALESCE($4, progress),
       message = COALESCE($5, message),
       worker_id = COALESCE($6, worker_id),
       lease_expires_at = now() + ($7 || ' seconds')::interval,
       started_at = COALESCE(started_at, now()),
       updated_at = now()
     WHERE id = $1 AND status NOT IN ('completed','failed','cancelled')
     RETURNING *`,
    [jobId, status || null, stage || null, progress ?? null, message ?? null, workerId || null, String(config.leaseSeconds)],
  );
  const job = rows[0];
  if (job) {
    await addEvent(jobId, { stage: job.stage, message: message || '', progress: progress ?? null, data: detail || null });
  }
  return job;
}

export async function saveCheckpoint(jobId, checkpoint, stage) {
  const { rows } = await query(
    `UPDATE jobs SET checkpoint = $2::jsonb, updated_at = now() WHERE id = $1 RETURNING id, checkpoint`,
    [jobId, JSON.stringify(checkpoint || {})],
  );
  if (rows[0] && stage) {
    await addEvent(jobId, { stage, message: `checkpoint saved (${stage})` });
  }
  return rows[0];
}

export async function completeJob(jobId, { workerId, metrics, speakers, segments, files }) {
  return withTransaction(async (client) => {
    const { rows } = await client.query(
      `UPDATE jobs SET
         status = 'completed', stage = 'done', progress = 1,
         message = 'dubbing complete', error = '',
         output_video_path = $2, output_srt_path = $3, output_audio_path = $4,
         metrics = $5::jsonb, speakers = $6::jsonb, segments = $7::jsonb,
         duration = COALESCE(($5::jsonb->'render'->>'duration')::double precision, duration),
         finished_at = now(), updated_at = now(), lease_expires_at = NULL
       WHERE id = $1 RETURNING *`,
      [
        jobId,
        files.video || null,
        files.srt || null,
        files.audio || null,
        JSON.stringify(metrics || {}),
        JSON.stringify(speakers || {}),
        JSON.stringify(segments || []),
      ],
    );
    const job = rows[0];
    if (!job) return null;
    await client.query(
      `UPDATE job_attempts SET status = 'completed', ended_at = now()
       WHERE job_id = $1 AND status = 'running'`,
      [jobId],
    );
    await client.query(
      `UPDATE workers SET
         active_jobs = GREATEST(active_jobs - 1, 0),
         total_jobs = total_jobs + 1,
         updated_at = now()
       WHERE id = $1`,
      [workerId || job.worker_id],
    );
    return job;
  });
}

export async function failJob(jobId, { workerId, error, retryable = true, resumeStage = '' }) {
  return withTransaction(async (client) => {
    const { rows } = await client.query('SELECT * FROM jobs WHERE id = $1 FOR UPDATE', [jobId]);
    const job = rows[0];
    if (!job) return null;
    const canRetry = retryable && job.attempts < job.max_attempts;
    await client.query(
      `UPDATE job_attempts SET status = 'failed', error = $2, ended_at = now()
       WHERE job_id = $1 AND status = 'running'`,
      [jobId, String(error || '').slice(0, 2000)],
    );
    await client.query(
      `UPDATE workers SET active_jobs = GREATEST(active_jobs - 1, 0),
         failed_jobs = failed_jobs + 1, last_error = $2, updated_at = now()
       WHERE id = $1`,
      [workerId || job.worker_id, String(error || '').slice(0, 500)],
    );
    const nextStatus = canRetry ? 'queued' : 'failed';
    const { rows: updated } = await client.query(
      `UPDATE jobs SET status = $2, error = $3, worker_id = NULL, lease_expires_at = NULL,
         stage = $4, progress = CASE WHEN $2 = 'queued' THEN 0 ELSE progress END,
         message = $5, updated_at = now(),
         finished_at = CASE WHEN $2 = 'failed' THEN now() ELSE NULL END
       WHERE id = $1 RETURNING *`,
      [
        jobId,
        nextStatus,
        String(error || '').slice(0, 2000),
        canRetry ? 'queued' : job.stage,
        canRetry ? `retry queued (attempt ${job.attempts}/${job.max_attempts})` : 'failed',
      ],
    );
    return { job: updated[0], retried: canRetry };
  });
}

export async function cancelJob(jobId) {
  const { rows } = await query(
    `UPDATE jobs SET status = 'cancelled', message = 'cancelled by user', finished_at = now(),
       updated_at = now(), lease_expires_at = NULL
     WHERE id = $1 AND status NOT IN ('completed','failed','cancelled') RETURNING *`,
    [jobId],
  );
  if (rows[0]) {
    await query(
      `UPDATE job_attempts SET status = 'cancelled', ended_at = now() WHERE job_id = $1 AND status = 'running'`,
      [jobId],
    );
    if (rows[0].worker_id) {
      await query('UPDATE workers SET active_jobs = GREATEST(active_jobs - 1, 0) WHERE id = $1', [rows[0].worker_id]);
    }
    await addEvent(jobId, { level: 'warn', stage: 'cancelled', message: 'job cancelled' });
  }
  return rows[0] || null;
}

export async function jobEvents(jobId, limit = 100) {
  const { rows } = await query(
    'SELECT * FROM job_events WHERE job_id = $1 ORDER BY id DESC LIMIT $2',
    [jobId, limit],
  );
  return rows.reverse();
}
