import { config } from './config.js';
import { query } from './db.js';
import { addEvent } from './jobs.js';
import { listWorkers, markStaleWorkersOffline, requeueExpiredLeases, workerToken } from './workers.js';

const probeFailures = new Map();

export async function probeWorker(worker) {
  if (!worker.base_url) return { ok: false, error: 'no base_url configured' };
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 8000);
  try {
    const token = await workerToken(worker);
    const response = await fetch(`${worker.base_url.replace(/\/$/, '')}/health`, {
      signal: controller.signal,
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    });
    if (!response.ok) {
      return { ok: false, error: `health returned ${response.status}` };
    }
    const body = await response.json();
    // A port that answers is not proof: refuse to credit a worker whose engine
    // reports a different identity, otherwise a stray local process can keep a
    // Colab slot "online" and absorb jobs meant for it.
    if (body.worker_id && body.worker_id !== worker.id) {
      return { ok: false, error: `identity mismatch: engine reports ${body.worker_id}` };
    }
    return { ok: true, body };
  } catch (error) {
    return { ok: false, error: error.name === 'AbortError' ? 'timeout' : error.message };
  } finally {
    clearTimeout(timer);
  }
}

async function refreshWorker(worker) {
  const result = await probeWorker(worker);
  if (result.ok) {
    probeFailures.delete(worker.id);
    const hardware = result.body.hardware || null;
    const capabilities = result.body.capabilities || null;
    const gpu = hardware?.gpu || null;
    const capacity = Number.isFinite(result.body.capacity) ? result.body.capacity : worker.capacity;
    await query(
      `UPDATE workers SET status = 'online', hardware = $2::jsonb, capabilities = $3::jsonb, gpu = $4::jsonb,
         capacity = $5, active_jobs = COALESCE($6, active_jobs), last_heartbeat = now(),
         last_error = '', updated_at = now()
       WHERE id = $1`,
      [
        worker.id,
        hardware ? JSON.stringify(hardware) : null,
        capabilities ? JSON.stringify(capabilities) : null,
        gpu ? JSON.stringify(gpu) : null,
        capacity,
        Number.isFinite(result.body.active_jobs) ? result.body.active_jobs : null,
      ],
    );
    return true;
  }

  const failures = (probeFailures.get(worker.id) || 0) + 1;
  probeFailures.set(worker.id, failures);
  if (failures >= 2) {
    await query(
      `UPDATE workers SET status = 'offline', active_jobs = 0, last_error = $2, updated_at = now()
       WHERE id = $1 AND status <> 'offline'`,
      [worker.id, String(result.error).slice(0, 300)],
    );
  } else {
    await query('UPDATE workers SET last_error = $2, updated_at = now() WHERE id = $1', [
      worker.id,
      String(result.error).slice(0, 300),
    ]);
  }
  return false;
}

export async function probeAllWorkers() {
  const workers = await listWorkers();
  const results = [];
  for (const worker of workers) {
    if (!worker.base_url) continue;
    const ok = await refreshWorker(worker);
    results.push({ id: worker.id, ok });
  }
  return results;
}

async function tick() {
  try {
    await markStaleWorkersOffline();
    const requeued = await requeueExpiredLeases();
    if (requeued.length > 0) {
      console.log(`[scheduler] requeued ${requeued.length} job(s) after worker loss`);
    }
  } catch (error) {
    console.error('[scheduler] tick failed:', error.message);
  }
}

let schedulerTimer = null;
let probeTimer = null;

export function startScheduler() {
  if (schedulerTimer) return;
  schedulerTimer = setInterval(tick, config.schedulerIntervalMs);
  probeTimer = setInterval(() => {
    probeAllWorkers().catch((error) => console.error('[scheduler] probe failed:', error.message));
  }, config.healthProbeIntervalMs);
  console.log(
    `[scheduler] running every ${config.schedulerIntervalMs}ms, health probes every ${config.healthProbeIntervalMs}ms`,
  );
}

export function stopScheduler() {
  if (schedulerTimer) clearInterval(schedulerTimer);
  if (probeTimer) clearInterval(probeTimer);
  schedulerTimer = null;
  probeTimer = null;
}

export async function logSchedulerEvent(jobId, message, level = 'info', stage = 'scheduler') {
  await addEvent(jobId, { level, stage, message });
}
