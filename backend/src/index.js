import { config, ensureStorage } from './config.js';
import { migrate, pool, waitForDatabase } from './db.js';
import { createApp } from './server.js';
import { startScheduler } from './scheduler.js';

async function main() {
  ensureStorage();
  await waitForDatabase();
  await migrate();
  startScheduler();
  const app = createApp();
  const server = app.listen(config.port, config.host, () => {
    console.log(`[jp2h] backend listening on http://${config.host}:${config.port}`);
    console.log(`[jp2h] storage root: ${config.storageRoot}`);
  });

  const shutdown = async (signal) => {
    console.log(`[jp2h] ${signal} received, shutting down`);
    server.close();
    await pool.end();
    process.exit(0);
  };
  process.on('SIGTERM', () => shutdown('SIGTERM'));
  process.on('SIGINT', () => shutdown('SIGINT'));
}

main().catch((error) => {
  console.error('[jp2h] fatal:', error);
  process.exit(1);
});
