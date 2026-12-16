import React, { useCallback, useRef, useState } from 'react';
import { formatBytes } from '../i18n.js';
import Icon from './Icon.jsx';

export default function UploadCard({ t, video, onVideo, bgm, onBgm, voiceReference, onVoiceReference, consent, onConsent, maxBytes, disabled }) {
  const [dragging, setDragging] = useState(false);
  const videoInput = useRef(null);
  const bgmInput = useRef(null);
  const refInput = useRef(null);

  const pickVideo = useCallback(
    (file) => {
      if (!file) return;
      onVideo(file);
    },
    [onVideo],
  );

  return (
    <section className="card">
      <h2>{t.uploadTitle}</h2>
      <p className="hint">{t.uploadHint.replace('{size}', formatBytes(maxBytes))}</p>

      {video ? (
        <div className="file-row">
          <div className="thumb"><Icon name="film" size={18} /></div>
          <div className="file-meta">
            <strong>{video.name}</strong>
            <span>{formatBytes(video.size)}</span>
          </div>
          <button type="button" className="link-button" onClick={() => onVideo(null)} disabled={disabled}>
            {t.removeFile}
          </button>
        </div>
      ) : (
        <div
          className={`dropzone ${dragging ? 'active' : ''}`}
          role="button"
          tabIndex={0}
          onClick={() => videoInput.current?.click()}
          onKeyDown={(event) => {
            if (event.key === 'Enter' || event.key === ' ') videoInput.current?.click();
          }}
          onDragOver={(event) => {
            event.preventDefault();
            setDragging(true);
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={(event) => {
            event.preventDefault();
            setDragging(false);
            pickVideo(event.dataTransfer.files?.[0]);
          }}
        >
          <div className="icon"><Icon name="upload" size={26} /></div>
          <strong>{t.chooseFile}</strong>
          <span>{t.uploadHint.replace('{size}', formatBytes(maxBytes))}</span>
          <input
            ref={videoInput}
            type="file"
            accept="video/*,.mkv,.ogv"
            hidden
            onChange={(event) => pickVideo(event.target.files?.[0])}
          />
        </div>
      )}

      <details className="optional">
        <summary><Icon name="music" size={17} /> {t.bgmTitle}</summary>
        <p className="hint" style={{ marginTop: 10 }}>
          {t.bgmHint}
        </p>
        {bgm ? (
          <div className="file-row">
            <div className="thumb"><Icon name="headphones" size={18} /></div>
            <div className="file-meta">
              <strong>{bgm.name}</strong>
              <span>{formatBytes(bgm.size)}</span>
            </div>
            <button type="button" className="link-button" onClick={() => onBgm(null)} disabled={disabled}>
              {t.removeFile}
            </button>
          </div>
        ) : (
          <button type="button" className="ghost-button" onClick={() => bgmInput.current?.click()} disabled={disabled}>
            <span className="plus">+</span> {t.bgmChoose}
          </button>
        )}
        <input
          ref={bgmInput}
          type="file"
          accept="audio/*"
          hidden
          onChange={(event) => onBgm(event.target.files?.[0] || null)}
        />
      </details>

      <details className="optional">
        <summary><Icon name="mic" size={17} /> {t.cloneTitle}</summary>
        <p className="hint" style={{ marginTop: 10 }}>
          {t.cloneHint}
        </p>
        {voiceReference ? (
          <div className="file-row">
            <div className="thumb"><Icon name="mic" size={18} /></div>
            <div className="file-meta">
              <strong>{voiceReference.name}</strong>
              <span>{formatBytes(voiceReference.size)}</span>
            </div>
            <button
              type="button"
              className="link-button"
              onClick={() => {
                onVoiceReference(null);
                onConsent(false);
              }}
              disabled={disabled}
            >
              {t.removeFile}
            </button>
          </div>
        ) : (
          <button
            type="button"
            className="ghost-button"
            onClick={() => refInput.current?.click()}
            disabled={disabled}
          >
            <span className="plus">+</span> {t.cloneTitle}
          </button>
        )}
        <input
          ref={refInput}
          type="file"
          accept="audio/*"
          hidden
          onChange={(event) => onVoiceReference(event.target.files?.[0] || null)}
        />
        {voiceReference ? (
          <label className="checkbox-row">
            <input type="checkbox" checked={consent} onChange={(event) => onConsent(event.target.checked)} />
            <span>{t.cloneConsent}</span>
          </label>
        ) : null}
      </details>
    </section>
  );
}
