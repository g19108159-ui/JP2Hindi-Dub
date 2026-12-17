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
    console.log(
      `[jp2h] uploads: max ${Math.round(config.maxUploadBytes / 1048576)} MB, request timeout ${Math.round(config.requestTimeoutMs / 1000)}s`,
    );
  });
  server.requestTimeout = config.requestTimeoutMs;
  server.headersTimeout = config.headersTimeoutMs;
  server.keepAliveTimeout = config.keepAliveTimeoutMs;
  server.on('clientError', (error, socket) => {
    if (error.code === 'ECONNRESET' || !socket.writable) return;
    socket.end('HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n');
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
