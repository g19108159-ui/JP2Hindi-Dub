import express from 'express';
import { config, providerPriority } from '../config.js';
import { adminAuth } from '../middleware/auth.js';
import { query } from '../db.js';
import { probeAllWorkers, probeWorker } from '../scheduler.js';
import { getWorker, listWorkers, publicWorker, registerWorker, setWorkerStatus, workerStats } from '../workers.js';

export const adminRouter = express.Router();

adminRouter.use(adminAuth);

adminRouter.get('/workers', async (req, res, next) => {
  try {
    const workers = await listWorkers();
    res.json({ workers: workers.map(publicWorker) });
  } catch (error) {
    next(error);
  }
});

adminRouter.post('/workers', async (req, res, next) => {
  try {
    const { id, name, provider, base_url: baseUrl, token, priority, capacity } = req.body || {};
    if (!id) return res.status(400).json({ error: 'id is required' });
    if (provider && !(provider in config.providerPriorities)) {
      return res.status(400).json({ error: `provider must be one of ${Object.keys(config.providerPriorities).join(', ')}` });
    }
    const worker = await registerWorker({
      id: String(id),
      name: name || String(id),
      provider: provider || 'local',
      baseUrl: baseUrl || '',
      token: token || '',
      priority: Number.isFinite(Number(priority)) && priority !== undefined ? Number(priority) : providerPriority(provider || 'local'),
      capacity: Number.isFinite(Number(capacity)) ? Number(capacity) : 1,
    });
    return res.status(201).json({ worker: publicWorker(worker) });
  } catch (error) {
    return next(error);
  }
});

adminRouter.patch('/workers/:id', async (req, res, next) => {
  try {
    const { status, priority, capacity, base_url: baseUrl, token, name } = req.body || {};
    const worker = await getWorker(req.params.id);
    if (!worker) return res.status(404).json({ error: 'worker not found' });
    const updated = await registerWorker({
      id: worker.id,
      name: name || worker.name,
      provider: worker.provider,
      baseUrl: baseUrl ?? worker.base_url,
      token: token || '',
      priority: Number.isFinite(Number(priority)) ? Number(priority) : worker.priority,
      capacity: Number.isFinite(Number(capacity)) ? Number(capacity) : worker.capacity,
    });
    if (status) await setWorkerStatus(worker.id, status);
    const fresh = await getWorker(worker.id);
    res.json({ worker: publicWorker(fresh || updated) });
  } catch (error) {
    next(error);
  }
});

adminRouter.delete('/workers/:id', async (req, res, next) => {
  try {
    const { rowCount } = await query('DELETE FROM workers WHERE id = $1', [req.params.id]);
    if (!rowCount) return res.status(404).json({ error: 'worker not found' });
    return res.json({ ok: true });
  } catch (error) {
    return next(error);
  }
});

adminRouter.post('/workers/:id/probe', async (req, res, next) => {
  try {
    const worker = await getWorker(req.params.id);
    if (!worker) return res.status(404).json({ error: 'worker not found' });
    const result = await probeWorker(worker);
    if (result.ok) {
      const body = result.body || {};
      await query(
        `UPDATE workers SET status='online', hardware=$2::jsonb, capabilities=$3::jsonb, gpu=$4::jsonb,
           capacity=COALESCE($5, capacity), last_heartbeat=now(), last_error='', updated_at=now()
         WHERE id=$1`,
        [
          worker.id,
          body.hardware ? JSON.stringify(body.hardware) : null,
          body.capabilities ? JSON.stringify(body.capabilities) : null,
          body.hardware?.gpu ? JSON.stringify(body.hardware.gpu) : null,
          Number.isFinite(body.capacity) ? body.capacity : null,
        ],
      );
    } else {
      await query('UPDATE workers SET status=$2, last_error=$3, updated_at=now() WHERE id=$1', [
        worker.id,
        'offline',
        String(result.error).slice(0, 300),
      ]);
    }
    res.json({
      ok: result.ok,
      error: result.error || null,
      hardware: result.body?.hardware || null,
      capabilities: result.body?.capabilities || null,
    });
  } catch (error) {
    next(error);
  }
});

adminRouter.post('/workers/probe-all', async (req, res, next) => {
  try {
    res.json({ results: await probeAllWorkers() });
  } catch (error) {
    next(error);
  }
});

adminRouter.get('/stats', async (req, res, next) => {
  try {
    const jobs = await query(
      `SELECT status, count(*)::int AS count FROM jobs GROUP BY status`,
    );
    const recent = await query(
      `SELECT id, status, stage, progress, original_filename, attempts, worker_id, created_at
       FROM jobs ORDER BY created_at DESC LIMIT 10`,
    );
    res.json({
      jobs: jobs.rows,
      workers: await workerStats(),
      recent: recent.rows,
      providerPriorities: config.providerPriorities,
    });
  } catch (error) {
    next(error);
  }
});
