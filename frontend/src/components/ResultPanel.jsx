import React from 'react';
import { downloadUrl } from '../api.js';
import Icon from './Icon.jsx';

export default function ResultPanel({ t, job, onReset }) {
  const speakers = Object.entries(job?.speakers || {});
  return (
    <section className="card">
      <div className="row-between">
        <h2 style={{ margin: 0 }}>
          <Icon name="check" size={20} className="title-icon" /> {t.done}
        </h2>
      </div>
      <video className="preview" controls playsInline src={`${downloadUrl(job.id, 'video').replace('/download/', '/preview/')}`} />

      {speakers.length > 0 ? (
        <div className="speakers">
          {speakers.map(([speaker, info]) => (
            <span className="speaker-pill" key={speaker}>
              {speaker} · {info.voice_label || info.voice}
            </span>
          ))}
        </div>
      ) : null}

      <div className="result-actions">
        <a className="primary-download" href={downloadUrl(job.id, 'video')} download>
          <Icon name="download" size={18} /> {t.downloadVideo}
        </a>
        <a className="secondary-download" href={downloadUrl(job.id, 'srt')} download>
          <Icon name="caption" size={18} /> {t.downloadSrt}
        </a>
        <a className="secondary-download" href={downloadUrl(job.id, 'audio')} download>
          <Icon name="wave" size={18} /> {t.downloadAudio}
        </a>
      </div>

      <button type="button" className="ghost-button" style={{ marginTop: 12 }} onClick={onReset}>
        <Icon name="clock" size={16} /> {t.startOver}
      </button>
    </section>
  );
}
