import { config, providerPriority } from './config.js';
import { encryptSecret, decryptSecret } from './crypto.js';
import { query, withTransaction } from './db.js';
import { addEvent } from './jobs.js';

export function publicWorker(row) {
  if (!row) return null;
  return {
    id: row.id,
    name: row.name,
    provider: row.provider,
    baseUrl: row.base_url,
    priority: row.priority,
    status: row.status,
    gpu: row.gpu,
    hardware: row.hardware,
    capabilities: row.capabilities,
    activeJobs: row.active_jobs,
    capacity: row.capacity,
    totalJobs: row.total_jobs,
    failedJobs: row.failed_jobs,
    lastHeartbeat: row.last_heartbeat,
    lastError: row.last_error,
    hasToken: Boolean(row.token_encrypted),
  };
}

export async function registerWorker({ id, name, provider, baseUrl, token, priority, capacity }) {
  const resolvedPriority = priority ?? providerPriority(provider);
  const encrypted = token ? encryptSecret(token) : '';
  const { rows } = await query(
    `INSERT INTO workers (id, name, provider, base_url, token_encrypted, priority, capacity, status)
     VALUES ($1, $2, $3, $4, $5, $6, $7, 'unknown')
     ON CONFLICT (id) DO UPDATE SET
       name = EXCLUDED.name,
       provider = EXCLUDED.provider,
       base_url = EXCLUDED.base_url,
       token_encrypted = CASE WHEN EXCLUDED.token_encrypted <> '' THEN EXCLUDED.token_encrypted ELSE workers.token_encrypted END,
       priority = EXCLUDED.priority,
       capacity = EXCLUDED.capacity,
       updated_at = now()
     RETURNING *`,
    [id, name || id, provider || 'local', baseUrl || '', encrypted, resolvedPriority, capacity ?? 1],
  );
  return rows[0];
}

export async function getWorker(id) {
  const { rows } = await query('SELECT * FROM workers WHERE id = $1', [id]);
  return rows[0] || null;
}

export async function listWorkers() {
  const { rows } = await query('SELECT * FROM workers ORDER BY priority ASC, name ASC');
  return rows;
}

export async function workerToken(row) {
  if (!row) return '';
  const decrypted = decryptSecret(row.token_encrypted);
  return decrypted || config.sharedWorkerToken;
}

export async function heartbeat(workerId, payload) {
  const { rows } = await query(
    `UPDATE workers SET
       status = 'online',
       hardware = COALESCE($2::jsonb, hardware),
       gpu = COALESCE($3::jsonb, gpu),
       capabilities = COALESCE($4::jsonb, capabilities),
       active_jobs = COALESCE($5, active_jobs),
       capacity = COALESCE($6, capacity),
       base_url = COALESCE(NULLIF($7, ''), base_url),
       last_heartbeat = now(),
       updated_at = now()
     WHERE id = $1 RETURNING *`,
    [
      workerId,
      payload.hardware ? JSON.stringify(payload.hardware) : null,
      payload.gpu ? JSON.stringify(payload.gpu) : null,
      payload.capabilities ? JSON.stringify(payload.capabilities) : null,
      Number.isFinite(payload.activeJobs) ? payload.activeJobs : null,
      Number.isFinite(payload.capacity) ? payload.capacity : null,
      payload.baseUrl || '',
    ],
  );
  return rows[0] || null;
}

export async function ensureWorkerFromHeartbeat(payload) {
  const existing = await getWorker(payload.workerId);
  if (existing) return existing;
  if (!config.autoRegisterWorkers) return null;
  return registerWorker({
    id: payload.workerId,
    name: payload.name || payload.workerId,
    provider: payload.provider || 'local',
    baseUrl: payload.baseUrl || '',
    token: '',
    priority: providerPriority(payload.provider || 'local'),
    capacity: Number.isFinite(payload.capacity) ? payload.capacity : 1,
  });
}

export async function setWorkerStatus(id, status) {
  const { rows } = await query('UPDATE workers SET status = $2, updated_at = now() WHERE id = $1 RETURNING *', [
    id,
    status,
  ]);
  return rows[0] || null;
}

export async function markStaleWorkersOffline() {
  const { rows } = await query(
    `UPDATE workers SET status = 'offline', active_jobs = 0, updated_at = now()
     WHERE status IN ('online','draining')
       AND (last_heartbeat IS NULL OR last_heartbeat < now() - ($1 || ' seconds')::interval)
     RETURNING *`,
    [String(config.workerOfflineSeconds)],
  );
  return rows;
}

/**
 * Best worker that could take a job right now (lowest priority number wins).
 * Colab 1 -> Colab 2 -> Kaggle -> local, exactly as required.
 */
export async function bestAvailableWorker(client = null) {
  const runner = client ? client.query.bind(client) : query;
  const { rows } = await runner(
    `SELECT id, priority, provider, active_jobs, capacity FROM workers
     WHERE status = 'online' AND active_jobs < capacity
     ORDER BY priority ASC, updated_at ASC LIMIT 1`,
  );
  return rows[0] || null;
}

/**
 * Claim the next queued job for a worker. A worker may only take a job when no
 * higher-priority worker is free, which keeps Colab 1 first in line.
 */
export async function claimJob(workerId) {
  return withTransaction(async (client) => {
    const { rows: workerRows } = await client.query(
      'SELECT * FROM workers WHERE id = $1 FOR UPDATE',
      [workerId],
    );
    const worker = workerRows[0];
    if (!worker || worker.status !== 'online') return null;
    if (worker.active_jobs >= worker.capacity) return null;

    const { rows: better } = await client.query(
      `SELECT id FROM workers
       WHERE status = 'online' AND active_jobs < capacity AND priority < $1 AND id <> $2
       ORDER BY priority ASC LIMIT 1`,
      [worker.priority, workerId],
    );
    if (better.length > 0) return null;

    const { rows: jobRows } = await client.query(
      `UPDATE jobs SET
         status = 'assigned',
         worker_id = $1,
         attempts = attempts + 1,
         started_at = COALESCE(started_at, now()),
         lease_expires_at = now() + ($2 || ' seconds')::interval,
         stage = 'queued',
         message = 'assigned to worker',
         updated_at = now()
       WHERE id = (
         SELECT id FROM jobs
         WHERE status = 'queued' AND attempts < max_attempts
         ORDER BY priority DESC, created_at ASC
         FOR UPDATE SKIP LOCKED LIMIT 1
       )
       RETURNING *`,
      [workerId, String(config.leaseSeconds)],
    );
    const job = jobRows[0];
    if (!job) return null;

    await client.query('UPDATE workers SET active_jobs = active_jobs + 1, updated_at = now() WHERE id = $1', [
      workerId,
    ]);
    const completedStages = Object.keys(job.checkpoint?.stages || {});
    await client.query(
      `INSERT INTO job_attempts (job_id, worker_id, status, resume_stage)
       VALUES ($1, $2, 'running', $3)`,
      [job.id, workerId, completedStages.at(-1) || ''],
    );
    return job;
  });
}

export async function requeueExpiredLeases() {
  const { rows } = await query(
    `UPDATE jobs SET
       status = CASE WHEN attempts >= max_attempts THEN 'failed' ELSE 'queued' END,
       worker_id = NULL,
       lease_expires_at = NULL,
       error = CASE WHEN attempts >= max_attempts
                    THEN 'worker lost during processing and attempts exhausted'
                    ELSE 'worker lease expired - requeued for failover' END,
       message = CASE WHEN attempts >= max_attempts THEN 'failed' ELSE 'requeued after worker failure' END,
       stage = CASE WHEN attempts >= max_attempts THEN stage ELSE 'queued' END,
       progress = CASE WHEN attempts >= max_attempts THEN progress ELSE 0 END,
       finished_at = CASE WHEN attempts >= max_attempts THEN now() ELSE NULL END,
       updated_at = now()
     WHERE status IN ('assigned','processing')
       AND lease_expires_at IS NOT NULL AND lease_expires_at < now()
     RETURNING *`,
    [],
  );
  for (const job of rows) {
    await query(
      `UPDATE job_attempts SET status = 'lost', ended_at = now(),
         error = 'lease expired (worker heartbeat lost)' WHERE job_id = $1 AND status = 'running'`,
      [job.id],
    );
    await addEvent(job.id, {
      level: 'warn',
      stage: job.stage,
      message: job.status === 'queued' ? 'worker lost - job requeued for another GPU' : 'job failed: no worker completed it',
    });
  }
  if (rows.length > 0) {
    await query(
      `UPDATE workers SET active_jobs = 0, updated_at = now()
       WHERE status <> 'online'`,
    );
  }
  return rows;
}

export async function workerStats() {
  const { rows } = await query(
    `SELECT provider, status, count(*)::int AS count,
            COALESCE(sum(active_jobs), 0)::int AS active,
            COALESCE(sum(capacity), 0)::int AS capacity
     FROM workers GROUP BY provider, status`,
  );
  return rows;
}
