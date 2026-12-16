import fs from 'node:fs';
import path from 'node:path';
import express from 'express';
import multer from 'multer';
import { config, providerPriority } from '../config.js';
import { bearerToken, safeEqual } from '../crypto.js';
import { addEvent, completeJob, failJob, getJob, saveCheckpoint, setProgress } from '../jobs.js';
import { probeWorker } from '../scheduler.js';
import { ensureWorkerFromHeartbeat, getWorker, heartbeat, claimJob, workerToken } from '../workers.js';
import { fileExists, outputDir } from '../storage.js';

export const internalRouter = express.Router();

const resultUpload = multer({
  dest: path.join(config.storageRoot, 'tmp'),
  limits: { fileSize: config.maxUploadBytes, files: 6 },
});

/**
 * Worker authentication with a bootstrap path: a worker registered by an admin
 * uses its own token; a brand new worker may present the shared WORKER_TOKEN and
 * is auto-registered (still authenticated, never anonymous).
 */
async function authenticateWorker(req, res, next) {
  try {
    const workerId = req.headers['x-worker-id'] || req.body?.worker_id || req.query?.worker_id;
    if (!workerId) return res.status(401).json({ error: 'missing X-Worker-Id' });
    const presented = bearerToken(req.headers.authorization);
    const worker = await getWorker(String(workerId));
    if (worker) {
      const expected = await workerToken(worker);
      if (!expected || !safeEqual(presented, expected)) {
        return res.status(403).json({ error: 'invalid worker token' });
      }
      req.worker = worker;
      return next();
    }
    if (config.sharedWorkerToken && safeEqual(presented, config.sharedWorkerToken)) {
      const registered = await ensureWorkerFromHeartbeat({
        workerId: String(workerId),
        name: req.body?.name || String(workerId),
        provider: req.body?.provider || 'local',
        baseUrl: req.body?.base_url || '',
        capacity: Number(req.body?.capacity) || 1,
      });
      if (!registered) return res.status(401).json({ error: 'unknown worker' });
      req.worker = registered;
      return next();
    }
    return res.status(401).json({ error: 'unknown worker' });
  } catch (error) {
    return next(error);
  }
}

async function assertJobOwnership(req, res) {
  const job = await getJob(req.params.id);
  if (!job) {
    res.status(404).json({ error: 'job not found' });
    return null;
  }
  if (job.worker_id && job.worker_id !== req.worker.id) {
    res.status(409).json({ error: `job is assigned to ${job.worker_id}` });
    return null;
  }
  return job;
}

internalRouter.post('/workers/heartbeat', authenticateWorker, async (req, res, next) => {
  try {
    const body = req.body || {};
    const worker = await heartbeat(req.worker.id, {
      hardware: body.hardware,
      gpu: body.gpu ?? body.hardware?.gpu ?? null,
      capabilities: body.capabilities,
      activeJobs: Number.isFinite(body.active_jobs) ? body.active_jobs : undefined,
      capacity: Number.isFinite(body.capacity) ? body.capacity : undefined,
      baseUrl: body.base_url,
    });
    res.json({
      ok: true,
      worker: { id: worker?.id, priority: worker?.priority, status: worker?.status },
      providerPriority: providerPriority(req.worker.provider),
    });
  } catch (error) {
    next(error);
  }
});

internalRouter.post('/queue/claim', authenticateWorker, async (req, res, next) => {
  try {
    const job = await claimJob(req.worker.id);
    if (!job) return res.status(204).end();
    await addEvent(job.id, {
      stage: 'assigned',
      message: `claimed by ${req.worker.id} (attempt ${job.attempts}/${job.max_attempts})`,
    });
    res.json({
      job: {
        id: job.id,
        original_filename: job.original_filename,
        input_url: `/internal/jobs/${job.id}/input`,
        bgm_url: job.bgm_path ? `/internal/jobs/${job.id}/bgm` : null,
        clone_url: job.clone_reference_path ? `/internal/jobs/${job.id}/clone` : null,
        options: {
          ...(job.options || {}),
          clone_reference: job.clone_reference_path ? 'clone-reference' : '',
        },
        checkpoint: job.checkpoint || {},
        attempts: job.attempts,
      },
    });
  } catch (error) {
    next(error);
  }
});

function streamFile(column) {
  return async (req, res, next) => {
    try {
      const job = await assertJobOwnership(req, res);
      if (!job) return undefined;
      const filePath = job[column];
      if (!filePath || !fileExists(filePath)) return res.status(404).json({ error: 'file missing' });
      res.setHeader('Content-Type', 'application/octet-stream');
      res.setHeader('Content-Disposition', `attachment; filename="${path.basename(filePath)}"`);
      return fs.createReadStream(filePath).pipe(res);
    } catch (error) {
      return next(error);
    }
  };
}

internalRouter.get('/jobs/:id/input', authenticateWorker, streamFile('input_path'));
internalRouter.get('/jobs/:id/bgm', authenticateWorker, streamFile('bgm_path'));
internalRouter.get('/jobs/:id/clone', authenticateWorker, streamFile('clone_reference_path'));

internalRouter.post('/jobs/:id/progress', authenticateWorker, async (req, res, next) => {
  try {
    const job = await assertJobOwnership(req, res);
    if (!job) return undefined;
    const body = req.body || {};
    const progress = Number.isFinite(body.progress) ? Math.max(0, Math.min(1, body.progress)) : null;
    const updated = await setProgress(job.id, {
      // any progress report on an assigned job means the worker started working
      status: 'processing',
      stage: typeof body.stage === 'string' ? body.stage.slice(0, 40) : null,
      progress,
      message: typeof body.message === 'string' ? body.message.slice(0, 400) : null,
      workerId: req.worker.id,
      detail: body.detail || null,
    });
    res.json({ ok: Boolean(updated), cancel: !updated || updated.status === 'cancelled' });
  } catch (error) {
    next(error);
  }
});

internalRouter.post('/jobs/:id/checkpoint', authenticateWorker, async (req, res, next) => {
  try {
    const job = await assertJobOwnership(req, res);
    if (!job) return undefined;
    const { checkpoint, stage } = req.body || {};
    if (!checkpoint || typeof checkpoint !== 'object') {
      return res.status(400).json({ error: 'checkpoint object required' });
    }
    await saveCheckpoint(job.id, checkpoint, typeof stage === 'string' ? stage : '');
    return res.json({ ok: true });
  } catch (error) {
    return next(error);
  }
});

internalRouter.post('/jobs/:id/complete', authenticateWorker, resultUpload.fields([
  { name: 'video', maxCount: 1 },
  { name: 'srt', maxCount: 1 },
  { name: 'audio', maxCount: 1 },
  { name: 'segments_json', maxCount: 1 },
]), async (req, res, next) => {
  try {
    const job = await assertJobOwnership(req, res);
    if (!job) return undefined;
    const dir = outputDir(job.id);
    const files = {};
    const video = req.files?.video?.[0];
    if (!video) return res.status(400).json({ error: 'video artefact is required' });
    const targets = {
      video: { file: video, name: 'dubbed.mp4' },
      srt: { file: req.files?.srt?.[0], name: 'hindi.srt' },
      audio: { file: req.files?.audio?.[0], name: 'hindi-dialogue.wav' },
    };
    for (const [key, entry] of Object.entries(targets)) {
      if (!entry.file) continue;
      const target = path.join(dir, entry.name);
      fs.renameSync(entry.file.path, target);
      files[key] = target;
    }
    const parseJson = (value, fallback) => {
      if (!value) return fallback;
      try {
        return JSON.parse(value);
      } catch {
        return fallback;
      }
    };
    const metrics = parseJson(req.body?.metrics, {});
    const speakers = parseJson(req.body?.speakers, {});
    const segments = parseJson(req.body?.segments, []);
    const updated = await completeJob(job.id, {
      workerId: req.worker.id,
      metrics,
      speakers,
      segments,
      files,
    });
    if (!updated) return res.status(404).json({ error: 'job vanished' });
    await addEvent(job.id, { stage: 'done', message: 'Hindi dubbed MP4 ready', progress: 1 });
    return res.json({ ok: true, job: updated.id });
  } catch (error) {
    return next(error);
  }
});

internalRouter.post('/jobs/:id/fail', authenticateWorker, async (req, res, next) => {
  try {
    const job = await assertJobOwnership(req, res);
    if (!job) return undefined;
    const { error: message, retryable, resume_stage: resumeStage } = req.body || {};
    const result = await failJob(job.id, {
      workerId: req.worker.id,
      error: message || 'worker reported failure',
      retryable: retryable !== false,
      resumeStage: resumeStage || '',
    });
    res.json({ ok: true, retried: Boolean(result?.retried) });
  } catch (error) {
    next(error);
  }
});

internalRouter.get('/jobs/:id/probe', authenticateWorker, async (req, res, next) => {
  try {
    const job = await assertJobOwnership(req, res);
    if (!job) return undefined;
    res.json({ job: { id: job.id, status: job.status, stage: job.stage } });
  } catch (error) {
    next(error);
  }
});

export { probeWorker };
