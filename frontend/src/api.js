const BASE = import.meta.env.VITE_API_BASE || '';

const UPLOAD_ATTEMPTS = 3;
// 512 MB on a slow mobile uplink takes minutes; the server allows 30.
const UPLOAD_TIMEOUT_MS = 30 * 60 * 1000;
const RETRY_STATUSES = new Set([0, 408, 425, 429, 500, 502, 503, 504]);

async function request(path, options = {}) {
  const response = await fetch(`${BASE}${path}`, options);
  const text = await response.text();
  let payload = null;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      payload = { raw: text };
    }
  }
  if (!response.ok) {
    const message = payload?.error || `request failed (${response.status})`;
    throw new Error(message);
  }
  return payload;
}

export function fetchConfig() {
  return request('/api/config');
}

export function fetchHealth() {
  return request('/api/health');
}

function serverErrorText(xhr) {
  const text = (xhr.responseText || '').trim();
  if (!text) return '';
  try {
    const payload = JSON.parse(text);
    if (payload?.error) return String(payload.error);
  } catch {
    /* response is not JSON */
  }
  return text.slice(0, 200);
}

function uploadFailure(xhr, reason) {
  const status = xhr.status || 0;
  const detail = serverErrorText(xhr);
  const parts = [reason];
  if (status) parts.push(`HTTP ${status}${xhr.statusText ? ` ${xhr.statusText}` : ''}`);
  if (detail) parts.push(detail);
  const error = new Error(parts.join(': '));
  error.status = status;
  error.retryable = RETRY_STATUSES.has(status);
  return error;
}

function uploadOnce({ video, bgm, voiceReference, consent, onProgress }) {
  const form = new FormData();
  form.append('video', video);
  if (bgm) form.append('bgm', bgm);
  if (voiceReference) {
    form.append('voice_reference', voiceReference);
    form.append('clone_consent', consent ? 'true' : 'false');
  }
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', `${BASE}/api/jobs`);
    xhr.timeout = UPLOAD_TIMEOUT_MS;
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable && onProgress) {
        onProgress(event.loaded / event.total);
      }
    };
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        let payload = {};
        try {
          payload = JSON.parse(xhr.responseText || '{}');
        } catch {
          payload = {};
        }
        resolve(payload.job);
        return;
      }
      reject(uploadFailure(xhr, 'upload rejected'));
    };
    // A dropped connection (proxy restart, stale keep-alive, flaky mobile data)
    // surfaces here with status 0 and an empty body.
    xhr.onerror = () => reject(uploadFailure(xhr, 'network error during upload'));
    xhr.ontimeout = () => reject(uploadFailure(xhr, 'upload timed out'));
    xhr.onabort = () => {
      const error = new Error('upload cancelled');
      error.retryable = false;
      reject(error);
    };
    xhr.send(form);
  });
}

export async function createJob({ onAttempt, ...options }) {
  let lastError = null;
  for (let attempt = 1; attempt <= UPLOAD_ATTEMPTS; attempt += 1) {
    if (onAttempt) onAttempt(attempt, UPLOAD_ATTEMPTS);
    if (options.onProgress) options.onProgress(0);
    try {
      return await uploadOnce(options);
    } catch (error) {
      lastError = error;
      if (attempt === UPLOAD_ATTEMPTS || !error.retryable) break;
      await new Promise((resolve) => setTimeout(resolve, 700 * 2 ** (attempt - 1)));
    }
  }
  throw lastError;
}

export function fetchJob(id) {
  return request(`/api/jobs/${id}`);
}

export function cancelJob(id) {
  return request(`/api/jobs/${id}`, { method: 'DELETE' });
}

export function subscribeJob(id, { onEvent, onSnapshot, onError }) {
  const source = new EventSource(`${BASE}/api/jobs/${id}/events`);
  source.addEventListener('snapshot', (event) => {
    const payload = JSON.parse(event.data);
    if (onSnapshot) onSnapshot(payload.job);
  });
  source.addEventListener('progress', (event) => {
    const payload = JSON.parse(event.data);
    if (onEvent) onEvent(payload);
  });
  source.onerror = () => {
    if (onError) onError(new Error('progress stream disconnected'));
  };
  return () => source.close();
}

export function downloadUrl(jobId, kind) {
  return `${BASE}/api/jobs/${jobId}/download/${kind}`;
}
