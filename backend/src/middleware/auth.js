import { config } from '../config.js';
import { bearerToken, safeEqual } from '../crypto.js';
import { getWorker, workerToken } from '../workers.js';

export function adminAuth(req, res, next) {
  if (config.adminToken) {
    if (!safeEqual(bearerToken(req.headers.authorization), config.adminToken)) {
      return res.status(401).json({ error: 'admin token required' });
    }
    return next();
  }
  // No admin token configured: only allow loopback in development.
  const remote = req.socket.remoteAddress || '';
  if (remote.includes('127.0.0.1') || remote.includes('::1')) return next();
  return res.status(403).json({ error: 'admin token not configured; refusing remote admin access' });
}

export async function workerAuth(req, res, next) {
  try {
    const workerId = req.headers['x-worker-id'] || req.body?.worker_id || req.query?.worker_id;
    if (!workerId) return res.status(401).json({ error: 'missing X-Worker-Id' });
    const worker = await getWorker(String(workerId));
    if (!worker) return res.status(401).json({ error: 'unknown worker' });
    const expected = await workerToken(worker);
    if (!expected) return res.status(401).json({ error: 'worker has no token configured' });
    if (!safeEqual(bearerToken(req.headers.authorization), expected)) {
      return res.status(403).json({ error: 'invalid worker token' });
    }
    req.worker = worker;
    return next();
  } catch (error) {
    return next(error);
  }
}
