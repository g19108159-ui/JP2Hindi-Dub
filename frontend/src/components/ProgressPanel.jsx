import React from 'react';

export const STAGE_ORDER = [
  'queued',
  'ingest',
  'transcribe',
  'diarize',
  'translate',
  'cast',
  'synthesize',
  'sync',
  'render',
  'package',
  'done',
];

export default function ProgressPanel({ t, job, uploadProgress, log, onCancel }) {
  const currentIndex = STAGE_ORDER.indexOf(job?.stage || 'queued');
  const percent = Math.round((job?.progress ?? 0) * 100);
  const uploading = !job && uploadProgress > 0;

  return (
    <section className="card">
      <div className="progress-head">
        <strong>{uploading ? t.chooseFile : job?.status === 'queued' ? t.queued : t.processing}</strong>
        <span>{uploading ? `${Math.round(uploadProgress * 100)}%` : `${percent}%`}</span>
      </div>
      <div className="bar">
        <div style={{ width: `${uploading ? Math.round(uploadProgress * 100) : Math.max(2, percent)}%` }} />
      </div>

      <ul className="stage-list">
        {STAGE_ORDER.filter((stage) => stage !== 'done').map((stage) => {
          const index = STAGE_ORDER.indexOf(stage);
          const state = index < currentIndex ? 'done' : index === currentIndex ? 'active' : '';
          return (
            <li key={stage} className={state}>
              <span className="dot">{state === 'done' ? '✓' : ''}</span>
              <span>{t.stages[stage] || stage}</span>
            </li>
          );
        })}
      </ul>

      <div className="log-line">{log || job?.message || ''}</div>

      {onCancel ? (
        <button type="button" className="link-button" style={{ marginTop: 10 }} onClick={onCancel}>
          {t.cancel}
        </button>
      ) : null}
    </section>
  );
}
