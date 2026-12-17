# Limitations and honest scope

This file lists what the project does **not** automate, and why. Nothing here is a
placeholder: each item is a deliberate boundary.

## Provider-imposed limits (cannot be automated)

1. **Starting Colab/Kaggle runtimes.** Colab's terms forbid creating or extending runtimes
   programmatically, so the notebooks only configure and connect an existing session.
   Someone has to open the notebook and press run — that is a human step, by design.
2. **Colab idle and quota limits.** Free sessions disconnect after ~90 minutes idle and are
   capped per day. The scheduler handles the consequences (lease expiry, re-queue, resume)
   but cannot prevent them.
3. **Kaggle session and weekly GPU hours.** Same story: 12 h sessions, ~30 GPU h/week.
4. **No permanent free GPU session.** Any design that claims otherwise would be abusing the
   providers.

## Quality ceilings of the free models

* NLLB-200-distilled-600M is good but not a human translator; long, idiomatic Japanese
  sentences can lose nuance. The engine already feeds it whole sentences with punctuation
  (Whisper punctuation prompt + sentence grouping) and post-edits the most common calques,
  which is what makes the offline path usable. It still misreads slang and rhetorical
  questions.
* Measured on the bundled clip: a 3B local LLM (Qwen2.5-3B-Instruct, CPU) was *worse* than
  NLLB for Japanese→Hindi and ~20× slower, so it is not enabled by default. For genuinely
  natural Hindi, point `JP2H_LLM_URL` at a larger model you can run for free (Ollama or
  llama.cpp with a 7B+ model, or a free-tier API you already have). The engine validates
  every LLM line and falls back to NLLB when a line comes back broken, so quality improves
  without risking failed jobs.
* Piper Hindi voices are clear and consistent but not studio quality. XTTS voice cloning is
  available (`TTS_BACKEND=xtts`, `pip install -e "ai-engine[clone]"`) and gives closer
  matching, at roughly 3–5× the synthesis time on a T4.
* Diarisation is embedding clustering, not a trained end-to-end diariser. It handles a
  handful of characters well; crowded scenes with overlapping speech can merge speakers.
* Emotion tags are prosody-derived (`angry/sad/happy/neutral`), not semantic.

## Operational notes

* **Retention.** Uploads and rendered files stay under `STORAGE_ROOT` until deleted. There
  is no automatic expiry — add a cron job or a storage lifecycle policy if you need one.
* **Single-node queue.** PostgreSQL is the queue and the event broker runs in-process, so
  the backend runs as one instance. Scaling out would need `LISTEN/NOTIFY` or Redis for SSE.
* **No user accounts.** Jobs are addressable by their UUID; anyone with the link can
  download. Put the deployment behind auth (basic auth, SSO proxy) if that matters.
* **Upload cap.** 512 MB by default (`MAX_UPLOAD_BYTES`). Longer films need a bigger cap and
  more disk, and processing time grows roughly linearly.
* **Cloned voices.** Cloning is only offered with an explicit consent checkbox and should
  only be used for voices you own. The engine never ships or downloads third-party voice
  models on its own.

## What the tests actually prove

`tests/e2e_dub.sh` runs a real dub of a 39 s Japanese interview clip on this machine and
asserts: MP4 is H.264 + AAC, length matches the source within 1.5 s, the SRT has ordered
Hindi cues, the dialogue track re-transcribes to Devanagari with Whisper, two distinct
Hindi voices are cast, the original Japanese audio is inaudible before the first Hindi
line, and the preferred provider wins the queue.

It does **not** prove GPU performance: this sandbox has no GPU, so the worker reports
`gpu: null` and runs on CPU. The GPU code paths (`float16`, CUDA Whisper, NVML reporting)
execute only on a real GPU host.
