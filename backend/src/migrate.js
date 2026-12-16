import { ensureStorage } from './config.js';
import { migrate, pool, waitForDatabase } from './db.js';

ensureStorage();
await waitForDatabase();
await migrate();
await pool.end();
console.log('[jp2h] migrations complete');
