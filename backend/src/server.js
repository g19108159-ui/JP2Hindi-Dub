import fs from 'node:fs';
import path from 'node:path';
import express from 'express';
import cors from 'cors';
import helmet from 'helmet';
import { config } from './config.js';
import { query } from './db.js';
import { adminRouter } from './routes/admin.js';
import { internalRouter } from './routes/internal.js';
import { publicRouter } from './routes/public.js';

export function createApp() {
  const app = express();
  app.disable('x-powered-by');
  app.set('trust proxy', config.trustProxy);

  app.use(
    helmet({
      contentSecurityPolicy: false,
      crossOriginResourcePolicy: { policy: 'cross-origin' },
    }),
  );
  const allowedOrigins = config.corsOrigins;
  app.use(
    cors((req, callback) => {
      const origin = req.headers.origin;
      // same-origin requests are always fine, even when the SPA is served from
      // this backend and the browser sends Origin for module/CORS requests
      let sameOrigin = false;
      if (origin) {
        try {
          sameOrigin = new URL(origin).host === req.headers.host;
        } catch {
          sameOrigin = false;
        }
      }
      const allowed = !origin || sameOrigin || allowedOrigins.length === 0 || allowedOrigins.includes(origin);
      callback(null, { origin: allowed, credentials: false });
    }),
  );
  app.use(express.json({ limit: '2mb' }));
  app.use(express.urlencoded({ extended: true, limit: '2mb' }));

  app.get('/api/health', async (req, res) => {
    try {
      const { rows } = await query(
        `SELECT
           (SELECT count(*)::int FROM workers WHERE status = 'online') AS workers_online,
           (SELECT count(*)::int FROM workers WHERE status = 'online' AND gpu IS NOT NULL) AS gpu_workers,
           (SELECT count(*)::int FROM jobs WHERE status IN ('queued','assigned','processing')) AS jobs_active`,
      );
      res.json({
        ok: true,
        service: 'jp2h-backend',
        version: '1.0.0',
        workersOnline: rows[0].workers_online,
        gpuWorkers: rows[0].gpu_workers,
        jobsActive: rows[0].jobs_active,
        providers: config.providerPriorities,
        time: new Date().toISOString(),
      });
    } catch (error) {
      res.status(503).json({ ok: false, error: 'database unavailable' });
    }
  });

  app.use('/api', publicRouter);
  app.use('/internal', internalRouter);
  app.use('/api/admin', adminRouter);

  const frontendDist = path.resolve(import.meta.dirname, '../../frontend/dist');
  if (fs.existsSync(frontendDist)) {
    // Hashed assets are immutable; the shell must always be revalidated or a new
    // deploy keeps serving stale JS from the browser cache.
    app.use(express.static(frontendDist, { index: false, maxAge: '1y', immutable: true }));
    app.get('*', (req, res, next) => {
      if (req.path.startsWith('/api') || req.path.startsWith('/internal')) return next();
      // never answer a missing hashed asset with the SPA shell
      if (path.extname(req.path)) return res.status(404).type('text/plain').send('not found');
      res.setHeader('Cache-Control', 'no-cache');
      return res.sendFile(path.join(frontendDist, 'index.html'));
    });
  }

  app.use((req, res) => {
    res.status(404).json({ error: 'not found' });
  });

  app.use((error, req, res, next) => {
    console.error('[api] error:', error.message);
    if (res.headersSent) return next(error);
    const status = error.status || (error.code === 'LIMIT_FILE_SIZE' ? 413 : 500);
    return res.status(status).json({ error: status === 500 ? 'internal error' : error.message });
  });

  return app;
}
