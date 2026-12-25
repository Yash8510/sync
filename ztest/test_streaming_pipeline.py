"""
Offline tests for the concurrent streaming audio pipeline.

These exercise the real ``AudioSpeechPipeline`` orchestration logic with the
heavy subsystems (mic capture, Silero VAD, Faster-Whisper) replaced by light
fakes, so no GPU, audio device, or model download is required.

They prove the three properties the streaming refactor was built for:

    1. speech -> pause -> speech is merged into one multi-part turn,
    2. a follow-up spoken *while the previous segment is still transcribing*
       is never flushed/lost (the original bug), and
    3. the pre-roll buffer prevents speech-onset clipping (zero sample loss).

Run with pytest::

    pytest ztest/test_streaming_pipeline.py -v

or standalone::

    python ztest/test_streaming_pipeline.py
"""

import asyncio
import sys
from pathlib import Path
from unittest import mock

import numpy as np
import pytest

# Make the project root importable when run directly.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.event_bus import EventBus  # noqa: E402

CHUNK = 1024
RATE = 16000

SPEECH_CFG = {
    "sample_rate": RATE,
    "chunk_size": CHUNK,
    "buffer_seconds": 5,
    "silence_threshold": 1.3,
    "continuation_grace_period": 2.0,
    "vad_preroll_seconds": 0.3,
    "stt_model": {"distil-large-v3.5": "distil-whisper/distil-large-v3.5"},
}


# --------------------------------------------------------------------------- fakes
class FakeVAD:
    """Speech iff the chunk's mean amplitude exceeds 0.5 (ones=speech, zeros=silence)."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def detect(self, audio: np.ndarray):
        is_speech = bool(np.mean(audio) > 0.5)
        return is_speech, (1.0 if is_speech else 0.0)


class FakeSTT:
    """Returns canned transcripts in order, after a configurable latency."""

    def __init__(self, *args, **kwargs) -> None:
        self.texts = []
        self.latency = 0.02
        self.calls = 0

    async def transcribe_async(self, audio: np.ndarray) -> str:
        self.calls += 1
        await asyncio.sleep(self.latency)
        return self.texts.pop(0) if self.texts else f"seg{self.calls}"


# ----------------------------------------------------------------------- helpers
def _chunk(kind: str) -> np.ndarray:
    return np.ones(CHUNK, dtype=np.float32) if kind == "speech" else np.zeros(CHUNK, dtype=np.float32)


def _n_chunks(seconds: float) -> int:
    return int(round(seconds * RATE / CHUNK))


def _feed(pipe, *specs) -> None:
    """Feed synthetic audio directly into the raw queue (simulating the mic callback).

    Each spec is a ``(seconds, kind)`` pair where kind is "speech" or "silence".
    """
    for seconds, kind in specs:
        for _ in range(_n_chunks(seconds)):
            pipe._raw_audio_queue.put_nowait(_chunk(kind))


def _make_pipeline(bus: EventBus):
    """Construct AudioSpeechPipeline with all heavy subsystems mocked out."""
    with mock.patch("audio.orchestrator.AudioCapture"), \
            mock.patch("audio.orchestrator.TurnTaker"), \
            mock.patch("audio.orchestrator.VADDectector", FakeVAD), \
            mock.patch("audio.orchestrator.STTEngine", FakeSTT):
        from audio.orchestrator import AudioSpeechPipeline
        return AudioSpeechPipeline(event_bus=bus, speech_cfg=SPEECH_CFG)


async def _run_workers(pipe):
    return [
        asyncio.create_task(pipe.vad_worker_loop()),
        asyncio.create_task(pipe.stt_worker_loop()),
    ]


async def _shutdown(pipe, workers):
    for w in workers:
        w.cancel()
    await asyncio.gather(*workers, return_exceptions=True)
    await pipe.stop_listening()


# ------------------------------------------------------------------------- tests
@pytest.mark.asyncio
async def test_speech_pause_speech_merges():
    """A pause longer than the segment threshold still merges into one turn."""
    bus = EventBus()
    segments = []
    bus.subscribe("audio.speech_segment_ready", lambda p: segments.append(p))

    pipe = _make_pipeline(bus)
    pipe.stt.texts = ["hello there", "how are you"]
    await pipe.start()
    workers = await _run_workers(pipe)
    try:
        _feed(
            pipe,
            (0.4, "silence"),   # fills the pre-roll buffer
            (1.5, "speech"),    # segment 1
            (1.6, "silence"),   # > 1.3s -> closes segment 1
            (1.2, "speech"),    # segment 2 (within continuation window)
            (1.6, "silence"),   # > 1.3s -> closes segment 2
        )
        turn = await pipe.get_next_complete_turn(continuation_grace_period=0.5)
    finally:
        await _shutdown(pipe, workers)

    assert len(segments) == 2, "expected exactly two speech segments"
    assert turn == "hello there how are you"


@pytest.mark.asyncio
async def test_followup_during_transcription_is_not_lost():
    """The original bug: speech arriving while STT runs must not be flushed."""
    bus = EventBus()
    pipe = _make_pipeline(bus)
    pipe.stt.texts = ["first part", "second part"]
    pipe.stt.latency = 0.6  # slow STT so segment 2 is queued while segment 1 decodes
    await pipe.start()
    workers = await _run_workers(pipe)
    try:
        _feed(
            pipe,
            (0.4, "silence"),
            (1.0, "speech"),    # segment 1
            (1.5, "silence"),   # closes segment 1 -> STT busy for 0.6s
            (1.0, "speech"),    # segment 2 arrives while STT still working
            (1.5, "silence"),   # closes segment 2
        )
        turn = await pipe.get_next_complete_turn(continuation_grace_period=1.0)
    finally:
        await _shutdown(pipe, workers)

    assert turn == "first part second part", f"follow-up speech was lost: {turn!r}"


@pytest.mark.asyncio
async def test_preroll_prevents_onset_clip():
    """The emitted segment must contain the pre-roll + all speech (no onset clip)."""
    bus = EventBus()
    seg_samples = []
    bus.subscribe("audio.speech_segment_ready", lambda p: seg_samples.append(p["samples"]))

    pipe = _make_pipeline(bus)
    pipe.stt.texts = ["x"]
    await pipe.start()
    workers = await _run_workers(pipe)
    try:
        speech_seconds = 1.0
        _feed(
            pipe,
            (0.5, "silence"),          # more than enough to fill the pre-roll
            (speech_seconds, "speech"),
            (1.5, "silence"),          # closes the segment
        )
        await pipe.get_next_complete_turn(continuation_grace_period=0.4)
    finally:
        await _shutdown(pipe, workers)

    assert len(seg_samples) == 1
    speech_samples = _n_chunks(speech_seconds) * CHUNK
    min_expected = speech_samples + pipe._preroll_chunks * CHUNK
    assert seg_samples[0] >= min_expected, (
        f"segment {seg_samples[0]} samples < speech+preroll {min_expected}; onset was clipped"
    )


if __name__ == "__main__":
    async def _main():
        await test_speech_pause_speech_merges()
        await test_followup_during_transcription_is_not_lost()
        await test_preroll_prevents_onset_clip()
        print("OK - all streaming pipeline tests passed")

    asyncio.run(_main())
