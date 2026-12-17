import fs from 'node:fs';
import path from 'node:path';
import express from 'express';
import multer from 'multer';
import rateLimit from 'express-rate-limit';
import { config } from '../config.js';
import { query } from '../db.js';
import { broker } from '../events.js';
import {
  cancelJob,
  createJob,
  getJob,
  isTerminal,
  jobEvents,
  listJobs,
  publicJob,
  STATUS,
} from '../jobs.js';
import { bgmPath, fileExists, removeQuietly, safeFilename, uploadPath } from '../storage.js';

export const publicRouter = express.Router();

const limiter = rateLimit({
  windowMs: 60_000,
  limit: 30,
  standardHeaders: 'draft-7',
  legacyHeaders: false,
});

const upload = multer({
  dest: path.join(config.storageRoot, 'tmp'),
  limits: { fileSize: config.maxUploadBytes, files: 3 },
});

const uploadFields = upload.fields([
  { name: 'video', maxCount: 1 },
  { name: 'bgm', maxCount: 1 },
  { name: 'voice_reference', maxCount: 1 },
]);

function mb(bytes) {
  return `${(bytes / 1048576).toFixed(1)} MB`;
}

/**
 * Multer wrapper that always answers with JSON.
 *
 * When a body is rejected mid-stream (too large, wrong field) multer stops
 * reading and the socket can be reset, which the browser reports as a network
 * error with no status. Draining the request first lets the 4xx response reach
 * the client, and every upload is logged so a user report can be traced.
 */
function receiveUpload(req, res, next) {
  const started = Date.now();
  const declared = Number.parseInt(req.headers['content-length'] ?? '', 10) || 0;
  const ceiling = config.maxUploadBytes + config.maxBgmBytes + 8 * 1048576;
  if (declared > ceiling) {
    console.warn(`[upload] rejected content-length ${mb(declared)} > ${mb(ceiling)}`);
    res.set('Connection', 'close');
    return res.status(413).json({ error: `upload too large: ${mb(declared)}, limit ${mb(ceiling)}` });
  }
  req.uploadStartedAt = started;
  let logged = false;
  const trace = (outcome) => {
    if (logged) return;
    logged = true;
    const elapsed = Date.now() - started;
    const line = `[upload] ${outcome} in ${elapsed}ms (${req.ip || 'unknown'}, ${mb(declared)})`;
    if (outcome.startsWith('http 2')) console.log(line);
    else console.warn(line);
  };
  res.on('finish', () => trace(`http ${res.statusCode}`));
  req.on('aborted', () => trace('aborted by client'));
  res.on('close', () => {
    if (!res.writableFinished) trace('connection closed before response');
  });

  uploadFields(req, res, (error) => {
    if (!error) return next();
    const tooLarge = error.code === 'LIMIT_FILE_SIZE';
    const status = tooLarge ? 413 : String(error.code || '').startsWith('LIMIT_') ? 400 : 500;
    const message = tooLarge
      ? `file too large: limit is ${Math.round(config.maxUploadBytes / 1048576)} MB`
      : status === 400
        ? `bad upload: ${error.message}`
        : 'upload failed';
    console.warn(`[upload] rejected (${error.code || 'error'}): ${error.message}`);
    if (res.headersSent) return res.end();
    res.set('Connection', 'close');
    // consume the rest of the body so the response is actually delivered
    req.resume();
    return res.status(status).json({ error: message });
  });
}

function validateUpload(file, allowedExt, allowedMime) {
  const ext = path.extname(file.originalname || '').toLowerCase();
  if (!allowedExt.has(ext)) return `unsupported file extension ${ext || '(none)'}`;
  if (file.mimetype && !allowedMime.has(file.mimetype) && !file.mimetype.startsWith('application/octet')) {
    return `unsupported content type ${file.mimetype}`;
  }
  if (file.size < 1024) return 'file is empty';
  return null;
}

function parseOptions(body) {
  const options = {
    casual_pronouns: body.casual_pronouns !== 'false' && body.casual_pronouns !== '0',
    colloquial: true,
    llm_rewrite: body.llm_rewrite !== 'false' && body.llm_rewrite !== '0',
    max_speakers: Math.min(8, Math.max(1, Number.parseInt(body.max_speakers ?? '4', 10) || 4)),
    clone_consent: String(body.clone_consent) === 'true' || String(body.clone_consent) === '1',
  };
  return options;
}

publicRouter.get('/config', (req, res) => {
  res.json({
    maxUploadBytes: config.maxUploadBytes,
    maxBgmBytes: config.maxBgmBytes,
    providers: Object.keys(config.providerPriorities),
  });
});

publicRouter.get('/jobs', async (req, res, next) => {
  try {
    const limit = Math.min(50, Math.max(1, Number.parseInt(req.query.limit ?? '10', 10) || 10));
    const jobs = await listJobs(limit);
    res.json({ jobs: jobs.map(publicJob) });
  } catch (error) {
    next(error);
  }
});

publicRouter.post('/jobs', limiter, receiveUpload, async (req, res, next) => {
  const tempFiles = [];
  try {
    const video = req.files?.video?.[0];
    if (!video) return res.status(400).json({ error: 'a video file is required' });
    tempFiles.push(video.path);
    console.log(
      `[upload] received ${video.originalname} (${mb(video.size)}) in ${Date.now() - (req.uploadStartedAt || Date.now())}ms from ${req.ip}`,
    );
    const videoError = validateUpload(video, config.allowedVideoExt, config.allowedVideoMime);
    if (videoError) return res.status(400).json({ error: videoError });

    const bgm = req.files?.bgm?.[0];
    if (bgm) {
      tempFiles.push(bgm.path);
      const bgmError = validateUpload(bgm, config.allowedAudioExt, config.allowedAudioMime);
      if (bgmError) return res.status(400).json({ error: `background music: ${bgmError}` });
    }

    const reference = req.files?.voice_reference?.[0];
    const options = parseOptions(req.body || {});
    if (reference) {
      tempFiles.push(reference.path);
      const refError = validateUpload(reference, config.allowedAudioExt, config.allowedAudioMime);
      if (refError) return res.status(400).json({ error: `voice reference: ${refError}` });
      if (!options.clone_consent) {
        return res.status(400).json({
          error: 'voice cloning requires explicit consent: you must own the rights to the reference voice',
        });
      }
    }

    const draft = await createJob({
      filename: safeFilename(video.originalname, '.mp4'),
      inputPath: 'pending',
      options,
    });

    const storedInput = uploadPath(draft.id, video.originalname);
    fs.renameSync(video.path, storedInput);
    let storedBgm = null;
    if (bgm) {
      storedBgm = bgmPath(draft.id, bgm.originalname);
      fs.renameSync(bgm.path, storedBgm);
    }
    let storedReference = null;
    if (reference) {
      storedReference = bgmPath(draft.id, `voice-reference${path.extname(reference.originalname) || '.wav'}`);
      fs.renameSync(reference.path, storedReference);
    }

    const { rows } = await query(
      `UPDATE jobs SET input_path = $2, bgm_path = $3, clone_reference_path = $4, options = $5::jsonb
       WHERE id = $1 RETURNING *`,
      [draft.id, storedInput, storedBgm, storedReference, JSON.stringify({
        ...options,
        clone_reference: storedReference || '',
        clone_consent: Boolean(storedReference && options.clone_consent),
      })],
    );
    res.status(201).json({ job: publicJob(rows[0]) });
  } catch (error) {
    next(error);
  } finally {
    for (const temp of tempFiles) {
      if (fs.existsSync(temp)) removeQuietly(temp);
    }
  }
});

publicRouter.get('/jobs/:id', async (req, res, next) => {
  try {
    const job = await getJob(req.params.id);
    if (!job) return res.status(404).json({ error: 'job not found' });
    res.json({ job: publicJob(job), events: await jobEvents(job.id, 40) });
  } catch (error) {
    next(error);
  }
});

publicRouter.get('/jobs/:id/events', async (req, res, next) => {
  try {
    const job = await getJob(req.params.id);
    if (!job) return res.status(404).json({ error: 'job not found' });
    res.writeHead(200, {
      'Content-Type': 'text/event-stream',
      'Cache-Control': 'no-cache, no-transform',
      Connection: 'keep-alive',
      'X-Accel-Buffering': 'no',
    });
    const send = (event, payload) => {
      res.write(`event: ${event}\ndata: ${JSON.stringify(payload)}\n\n`);
    };
    send('snapshot', { job: publicJob(job) });
    const unsubscribe = broker.subscribe(job.id, (event) => send('progress', event));
    const heartbeat = setInterval(() => res.write(': keepalive\n\n'), 15_000);
    const poll = setInterval(async () => {
      try {
        const latest = await getJob(job.id);
        if (latest && isTerminal(latest.status)) {
          send('snapshot', { job: publicJob(latest) });
          cleanup();
          res.end();
        }
      } catch {
        /* ignore transient errors */
      }
    }, 5000);
    const cleanup = () => {
      clearInterval(heartbeat);
      clearInterval(poll);
      unsubscribe();
    };
    req.on('close', cleanup);
  } catch (error) {
    next(error);
  }
});

const DOWNLOAD_COLUMNS = {
  video: { column: 'output_video_path', ext: '.mp4', suffix: 'hindi-dubbed' },
  srt: { column: 'output_srt_path', ext: '.srt', suffix: 'hindi' },
  audio: { column: 'output_audio_path', ext: '.wav', suffix: 'hindi-dialogue' },
};

publicRouter.get('/jobs/:id/download/:kind', async (req, res, next) => {
  try {
    const mapping = DOWNLOAD_COLUMNS[req.params.kind];
    if (!mapping) return res.status(400).json({ error: 'kind must be video, srt or audio' });
    const job = await getJob(req.params.id);
    if (!job) return res.status(404).json({ error: 'job not found' });
    if (job.status !== STATUS.completed) return res.status(409).json({ error: `job is ${job.status}` });
    const filePath = job[mapping.column];
    if (!filePath || !fileExists(filePath)) return res.status(410).json({ error: 'file no longer available' });
    const downloadName = `jp2h-${job.id.slice(0, 8)}-${mapping.suffix}${mapping.ext}`;
    res.setHeader('Content-Type', req.params.kind === 'video' ? 'video/mp4' : 'application/octet-stream');
    res.setHeader('Content-Disposition', `attachment; filename="${downloadName}"`);
    fs.createReadStream(filePath).pipe(res);
  } catch (error) {
    next(error);
  }
});

publicRouter.get('/jobs/:id/preview/:kind', async (req, res, next) => {
  try {
    const mapping = DOWNLOAD_COLUMNS[req.params.kind];
    if (!mapping) return res.status(400).json({ error: 'kind must be video, srt or audio' });
    const job = await getJob(req.params.id);
    if (!job) return res.status(404).json({ error: 'job not found' });
    const filePath = job[mapping.column];
    if (!filePath || !fileExists(filePath)) return res.status(404).json({ error: 'file not ready' });
    res.type(req.params.kind === 'video' ? 'video/mp4' : 'application/octet-stream');
    return res.sendFile(path.resolve(filePath));
  } catch (error) {
    return next(error);
  }
});

publicRouter.delete('/jobs/:id', async (req, res, next) => {
  try {
    const job = await cancelJob(req.params.id);
    if (!job) return res.status(409).json({ error: 'job not found or already finished' });
    res.json({ job: publicJob(job) });
  } catch (error) {
    next(error);
  }
});
