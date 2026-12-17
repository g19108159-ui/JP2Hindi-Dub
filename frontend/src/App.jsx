import React, { useCallback, useEffect, useRef, useState } from 'react';
import { cancelJob, createJob, downloadUrl, fetchHealth, subscribeJob } from './api.js';
import { STRINGS } from './i18n.js';
import UploadCard from './components/UploadCard.jsx';
import ProgressPanel from './components/ProgressPanel.jsx';
import ResultPanel from './components/ResultPanel.jsx';
import Icon from './components/Icon.jsx';

const TERMINAL = new Set(['completed', 'failed', 'cancelled']);

export default function App() {
  const [lang, setLang] = useState('en');
  const t = STRINGS[lang];

  const [video, setVideo] = useState(null);
  const [bgm, setBgm] = useState(null);
  const [voiceReference, setVoiceReference] = useState(null);
  const [consent, setConsent] = useState(false);

  const [phase, setPhase] = useState('idle'); // idle | uploading | processing | done | error
  const [job, setJob] = useState(null);
  const [uploadProgress, setUploadProgress] = useState(0);
  const [log, setLog] = useState('');
  const [error, setError] = useState('');
  const [health, setHealth] = useState(null);
  const [maxBytes, setMaxBytes] = useState(512 * 1024 * 1024);
  const unsubscribe = useRef(null);

  useEffect(() => {
    let mounted = true;
    const load = async () => {
      try {
        const data = await fetchHealth();
        if (mounted) setHealth(data);
      } catch {
        if (mounted) setHealth(null);
      }
    };
    load();
    const timer = setInterval(load, 20000);
    fetch('/api/config')
      .then((response) => (response.ok ? response.json() : null))
      .then((config) => {
        if (config?.maxUploadBytes) setMaxBytes(config.maxUploadBytes);
      })
      .catch(() => {});
    return () => {
      mounted = false;
      clearInterval(timer);
      if (unsubscribe.current) unsubscribe.current();
    };
  }, []);

  const stopStream = useCallback(() => {
    if (unsubscribe.current) {
      unsubscribe.current();
      unsubscribe.current = null;
    }
  }, []);

  const trackJob = useCallback(
    (jobId) => {
      stopStream();
      unsubscribe.current = subscribeJob(jobId, {
        onSnapshot: (snapshot) => {
          setJob(snapshot);
          if (snapshot.status === 'completed') {
            setPhase('done');
            stopStream();
          } else if (snapshot.status === 'failed') {
            setPhase('error');
            setError(snapshot.error || 'dubbing failed');
            stopStream();
          } else if (snapshot.status === 'cancelled') {
            setPhase('error');
            setError(t.cancelDone);
            stopStream();
          }
        },
        onEvent: (event) => {
          if (event.message) setLog(event.message);
        },
        onError: () => {
          // fall back to polling if SSE drops
          const poll = setInterval(async () => {
            try {
              const data = await fetch(`/api/jobs/${jobId}`).then((r) => r.json());
              setJob(data.job);
              if (TERMINAL.has(data.job.status)) {
                clearInterval(poll);
                setPhase(data.job.status === 'completed' ? 'done' : 'error');
                if (data.job.status !== 'completed') setError(data.job.error || t.errorTitle);
              }
            } catch {
              clearInterval(poll);
            }
          }, 4000);
        },
      });
    },
    [stopStream, t],
  );

  const startDubbing = useCallback(async () => {
    if (!video) {
      setError(t.needFile);
      return;
    }
    setError('');
    setLog('');
    setPhase('uploading');
    setUploadProgress(0);
    setJob(null);
    try {
      const created = await createJob({
        video,
        bgm,
        voiceReference,
        consent,
        onProgress: (fraction) => setUploadProgress(fraction),
        onAttempt: (attempt, total) => {
          setLog(attempt === 1 ? '' : t.uploadRetry.replace('{n}', attempt).replace('{total}', total));
        },
      });
      setJob(created);
      setPhase('processing');
      trackJob(created.id);
    } catch (uploadError) {
      setPhase('error');
      setError(`${t.uploadFailed}: ${uploadError.message}`);
    }
  }, [video, bgm, voiceReference, consent, trackJob, t]);

  const onCancel = useCallback(async () => {
    if (!job) return;
    try {
      await cancelJob(job.id);
      setPhase('error');
      setError(t.cancelDone);
      stopStream();
    } catch (cancelError) {
      setError(cancelError.message);
    }
  }, [job, stopStream, t]);

  const reset = useCallback(() => {
    stopStream();
    setVideo(null);
    setBgm(null);
    setVoiceReference(null);
    setConsent(false);
    setJob(null);
    setPhase('idle');
    setError('');
    setLog('');
    setUploadProgress(0);
  }, [stopStream]);

  const busy = phase === 'uploading' || phase === 'processing';
  const workersOnline = health?.workersOnline ?? 0;
  const gpuWorkers = health?.gpuWorkers ?? 0;
  const workerLabel = gpuWorkers > 0
    ? (workersOnline === 1 ? t.gpuWorkerOnline : t.gpuWorkersOnline)
    : (workersOnline === 1 ? t.workerOnline : t.workersOnline);

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          <span className="brand-mark"><Icon name="film" size={20} /></span>
          <span>JP2Hindi Dub</span>
        </div>
        <button type="button" className="lang-toggle" onClick={() => setLang(lang === 'en' ? 'bn' : 'en')}>
          {t.language}
        </button>
      </header>

      <section className="hero">
        <h1>{t.headline}</h1>
        <p>{t.sub}</p>
        <div className="chips">
          <span className={`chip ${workersOnline > 0 ? 'online' : 'offline'}`}>
            <span className={`dot ${workersOnline > 0 ? 'on' : 'off'}`} /> {workersOnline} {workerLabel}
          </span>
          <span className="chip">{t.natural}</span>
          <span className="chip">{t.free}</span>
          <span className="chip">{t.mobile}</span>
        </div>
      </section>

      {error ? (
        <div className="alert error">
          <span>{error}</span>
          {video && !busy ? (
            <button type="button" className="link-button retry" onClick={startDubbing}>
              {t.retry}
            </button>
          ) : null}
        </div>
      ) : null}
      {workersOnline === 0 && phase !== 'done' ? <div className="alert warn">{t.workersOffline}</div> : null}

      {phase === 'done' && job ? <ResultPanel t={t} job={job} onReset={reset} /> : null}

      {phase !== 'done' ? (
        <>
          <UploadCard
            t={t}
            video={video}
            onVideo={setVideo}
            bgm={bgm}
            onBgm={setBgm}
            voiceReference={voiceReference}
            onVoiceReference={setVoiceReference}
            consent={consent}
            onConsent={setConsent}
            maxBytes={maxBytes}
            disabled={busy}
          />

          {busy || (phase === 'error' && job) ? (
            <ProgressPanel t={t} job={job} uploadProgress={uploadProgress} log={log} onCancel={job ? onCancel : undefined} />
          ) : null}

          <button
            type="button"
            className={`dub-button ${busy ? 'busy' : ''}`}
            onClick={startDubbing}
            disabled={busy || !video}
          >
            {busy ? (
              t.dubButtonBusy
            ) : (
              <>
                <Icon name="play" size={20} /> {t.dubButton}
              </>
            )}
          </button>
        </>
      ) : null}

      <footer className="footer">
        <div>{t.privacy}</div>
        <div>
          Colab GPU 1 → Colab GPU 2 → Kaggle GPU · Whisper · NLLB · Piper · FFmpeg
        </div>
        {job?.id ? <div>job {job.id.slice(0, 8)}</div> : null}
      </footer>
    </div>
  );
}
