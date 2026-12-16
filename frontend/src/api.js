const BASE = import.meta.env.VITE_API_BASE || '';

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

export function createJob({ video, bgm, voiceReference, consent, onProgress }) {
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
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable && onProgress) {
        onProgress(event.loaded / event.total);
      }
    };
    xhr.onload = () => {
      let payload = {};
      try {
        payload = JSON.parse(xhr.responseText || '{}');
      } catch {
        payload = {};
      }
      if (xhr.status >= 200 && xhr.status < 300) resolve(payload.job);
      else reject(new Error(payload.error || `upload failed (${xhr.status})`));
    };
    xhr.onerror = () => reject(new Error('network error during upload'));
    xhr.send(form);
  });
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
