"""Push-to-talk voice recording + Whisper transcription (local, no API key)."""
import logging
import threading
from typing import Optional

import numpy as np
import sounddevice as sd
import whisper

SAMPLE_RATE = 16000
CHANNELS = 1

log = logging.getLogger(__name__)

# Load once at import time. Upgraded tiny → base.en → small.en as real-world
# commands kept getting mangled ("what did I just search" → "we're going to
# search"). small.en: ~11s load at boot, ~0.6s per utterance — worth it.
_model = whisper.load_model("small.en")
log.info("Whisper model loaded.")


def record(
    stop_event: threading.Event,
    max_seconds: float = 30.0,
    silence_after: float = 2.5,
    no_speech_timeout: float = 7.0,
) -> np.ndarray:
    """Record from mic until stop_event is set, or speech ends naturally.

    Auto-stop rules (for tap-to-talk), tuned so a stray click or the beat
    before you start talking never cuts you off:
      - "speech heard" requires MIN_SPEECH seconds of CUMULATIVE loud audio,
        not a single chunk — a transient blip can't arm the stop
      - only after real speech, `silence_after` seconds of quiet ends it
      - a START_GRACE window at the top never auto-stops (you're inhaling)
      - if no real speech within `no_speech_timeout`, give up
      - hard cap at `max_seconds`
    Hold-to-talk still works: releasing the hotkey sets stop_event.
    """
    MIN_SPEECH  = 0.5         # cumulative loud audio before we trust "speech"
    START_GRACE = 1.5         # never stop in the first moment (drawing breath)
    speech_rms  = 450.0       # int16 RMS above this counts as speech

    chunks = []
    speech_dur = 0.0          # cumulative seconds above threshold
    silent_for = 0.0
    total = 0.0
    chunk_dur = 512 / SAMPLE_RATE
    try:
        with sd.InputStream(samplerate=SAMPLE_RATE, channels=CHANNELS, dtype="int16") as stream:
            while not stop_event.is_set():
                data, _ = stream.read(512)
                chunks.append(data.copy())
                total += chunk_dur

                rms = float(np.sqrt(np.mean(data.astype(np.float32) ** 2)))
                if rms >= speech_rms:
                    speech_dur += chunk_dur
                    silent_for = 0.0
                else:
                    silent_for += chunk_dur

                heard_speech = speech_dur >= MIN_SPEECH

                if total < START_GRACE:
                    continue
                if heard_speech and silent_for >= silence_after:
                    log.info("Recording auto-stopped after %.1fs (%.1fs speech)", total, speech_dur)
                    break
                if not heard_speech and total >= no_speech_timeout:
                    log.info("Recording auto-stopped: no sustained speech within %.0fs", no_speech_timeout)
                    break
                if total >= max_seconds:
                    log.info("Recording auto-stopped at %.0fs cap", max_seconds)
                    break
    except Exception as e:
        log.warning("Recording error: %s", e)
    return np.concatenate(chunks) if chunks else np.zeros(0, dtype="int16")


def transcribe(audio_arr: np.ndarray) -> Optional[str]:
    """Transcribe int16 audio using local Whisper model."""
    if len(audio_arr) < SAMPLE_RATE * 0.4:
        return None

    # Whisper expects float32 in [-1, 1] at 16kHz
    audio_float = audio_arr.flatten().astype(np.float32) / 32768.0
    max_amp = np.abs(audio_float).max()
    # If peak is below 2% of full scale it's ambient noise, not speech — skip
    if max_amp < 0.02:
        log.info("Transcription skipped: audio too quiet (noise floor only)")
        return None
    # Normalize so quiet mics still reach Whisper clearly
    audio_float = audio_float / max_amp * 0.5
    try:
        result = _model.transcribe(
            audio_float,
            language="en",
            fp16=False,
            no_speech_threshold=0.7,   # discard segments Whisper thinks are silence
            logprob_threshold=-0.8,    # drop low-confidence hallucinations
        )
        text = result["text"].strip()
        # Whisper returns empty or "[Music]" type tokens for silence — drop them
        if not text or text.startswith("[") or text.startswith("("):
            log.info("Transcription skipped: non-speech output %r", text)
            return None
        log.info("Transcribed: %r", text)
        return text
    except Exception as e:
        log.warning("Transcription error: %s", e)
        return None
