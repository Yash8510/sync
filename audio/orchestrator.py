"""
Streaming audio orchestrator for S.Y.N.C.

Runs a fully concurrent, non-blocking producer/consumer pipeline::

    PortAudio C-thread ──▶ _raw_audio_queue ──▶ vad_worker_loop
                                            ──▶ _speech_segment_queue ──▶ stt_worker_loop
                                            ──▶ _transcript_queue ──▶ get_next_complete_turn

The VAD loop never blocks on STT: heavy Faster-Whisper inference is offloaded
to worker threads via ``STTEngine.transcribe_async`` (``asyncio.to_thread``).
No queue is ever flushed, so speech that arrives while a previous segment is
still transcribing is preserved and merged into the active conversation turn.
"""

import asyncio
import logging
from collections import deque
from typing import Deque, Dict, List, Optional

import numpy as np

from audio.capture import AudioCapture
from audio.turn_taking import TurnTaker
from audio.vad import VADDectector
from core.event_bus import EventBus
from speech.stt import STTEngine

logger = logging.getLogger(__name__)


class AudioSpeechPipeline:
    """Coordinates capture, VAD, STT and turn aggregation as concurrent tasks."""

    def __init__(
        self,
        event_bus: EventBus,
        speech_cfg: Dict,
    ) -> None:
        self.event_bus = event_bus
        self.sample_rate: int = speech_cfg.get("sample_rate", 16000)
        self.chunk_size: int = speech_cfg.get("chunk_size", 1024)

        # Timing parameters (seconds).
        self.silence_threshold: float = speech_cfg.get("silence_threshold", 1.3)
        self.continuation_grace_period: float = speech_cfg.get("continuation_grace_period", 2.0)
        preroll_seconds: float = speech_cfg.get("vad_preroll_seconds", 0.3)

        # Number of recent non-speech chunks kept to prepend on speech onset so
        # the first word is never clipped (part of the zero sample-loss guarantee).
        self._preroll_chunks: int = max(1, int(preroll_seconds * self.sample_rate / self.chunk_size))

        # Subsystems.
        self.capture = AudioCapture(
            sample_rate=self.sample_rate,
            chunk_size=self.chunk_size,
            buffer_seconds=speech_cfg.get("buffer_seconds", 5),
        )
        self.vad = VADDectector(sample_rate=self.sample_rate)
        self.turn_taker = TurnTaker(
            silence_threshold=self.silence_threshold,
            sample_rate=self.sample_rate,
            vad_detector=self.vad,
        )
        self.stt = STTEngine(
            model_size=speech_cfg["stt_model"]["distil-large-v3.5"],
            device="cuda",
            compute_type="float32",
        )

        # Runtime state (all mutated only on the asyncio loop thread).
        self._is_running: bool = False
        self._in_speech: bool = False
        self._pending_stt: int = 0
        self._loop: Optional[asyncio.AbstractEventLoop] = None

        # Async queues are created inside the running loop (see ``start``) so they
        # bind to the correct event loop under Python 3.10.
        self._raw_audio_queue: Optional[asyncio.Queue] = None
        self._speech_segment_queue: Optional[asyncio.Queue] = None
        self._transcript_queue: Optional[asyncio.Queue] = None

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        """Bind the running loop, create queues, and start the microphone stream.

        Must be awaited from within the background asyncio loop *before* the
        worker tasks are spawned.
        """
        self._loop = asyncio.get_running_loop()
        self._raw_audio_queue = asyncio.Queue()
        self._speech_segment_queue = asyncio.Queue()
        self._transcript_queue = asyncio.Queue()
        self._is_running = True
        self._in_speech = False
        self._pending_stt = 0

        self.capture.set_chunk_callaback(self._on_audio_callback)
        self.capture.start()
        await self.event_bus.publish("audio.listening_started", {})
        logger.info(
            "Streaming pipeline started (silence=%.2fs, grace=%.2fs, preroll=%d chunks)",
            self.silence_threshold, self.continuation_grace_period, self._preroll_chunks,
        )

    async def stop_listening(self) -> None:
        """Stop the microphone stream and mark the pipeline as not running."""
        self._is_running = False
        try:
            self.capture.stop()
        except Exception as e:
            logger.warning("Error stopping capture: %s", e)
        await self.event_bus.publish("audio.listening_stopped", {})
        logger.info("Streaming pipeline stopped")

    # ------------------------------------------------------------- mic ingestion
    def _on_audio_callback(self, chunk: np.ndarray) -> None:
        """PortAudio C-thread callback.

        Marshals each captured chunk onto the asyncio loop thread-safely. Never
        blocks and never drops chunks (the raw queue is unbounded).
        """
        loop = self._loop
        if loop is None or not self._is_running or self._raw_audio_queue is None:
            return
        try:
            loop.call_soon_threadsafe(self._raw_audio_queue.put_nowait, chunk)
        except RuntimeError:
            # Event loop is closing during shutdown; safe to ignore.
            pass

    # ------------------------------------------------------------- worker: VAD
    async def vad_worker_loop(self) -> None:
        """Continuously classify audio and emit finalized speech segments.

        Runs until cancelled. Never blocks on STT and never flushes pending
        audio. A pre-roll buffer seeds each segment so speech onset is not
        clipped, and silence is measured by accumulated sample duration so
        segmentation is deterministic regardless of scheduling jitter.
        """
        assert self._raw_audio_queue is not None and self._speech_segment_queue is not None

        preroll: Deque[np.ndarray] = deque(maxlen=self._preroll_chunks)
        segment: List[np.ndarray] = []
        silence_run = 0.0  # seconds of contiguous non-speech within the current segment

        logger.info("VAD worker loop started")
        try:
            while self._is_running:
                chunk = await self._raw_audio_queue.get()
                chunk_dur = len(chunk) / self.sample_rate
                is_speech, _confidence = self.vad.detect(chunk)

                if not self._in_speech:
                    preroll.append(chunk)
                    if is_speech:
                        # Speech onset: seed with pre-roll so the leading edge
                        # of the first word is preserved.
                        self._in_speech = True
                        silence_run = 0.0
                        segment = list(preroll)
                        segment.append(chunk)
                        await self.event_bus.publish("audio.speech_started", {})
                        logger.debug("Speech onset detected")
                else:
                    # Keep every chunk, including short intra-segment pauses.
                    segment.append(chunk)
                    silence_run = 0.0 if is_speech else silence_run + chunk_dur
                    if silence_run >= self.silence_threshold:
                        audio = (
                            np.concatenate(segment) if segment else np.empty(0, dtype=np.float32)
                        )
                        segment = []
                        self._in_speech = False
                        if audio.size > 0:
                            self._pending_stt += 1
                            await self._speech_segment_queue.put(audio)
                            await self.event_bus.publish(
                                "audio.speech_segment_ready", {"samples": int(audio.size)}
                            )
                            logger.debug(
                                "Segment finalized: %d samples (%.2fs)",
                                audio.size, audio.size / self.sample_rate,
                            )
        except asyncio.CancelledError:
            logger.info("VAD worker loop cancelled")
            raise
        except Exception as e:  # pragma: no cover - defensive
            logger.exception("VAD worker loop error: %s", e)

    # ------------------------------------------------------------- worker: STT
    async def stt_worker_loop(self) -> None:
        """Consume speech segments and transcribe them off the event loop.

        A single worker preserves FIFO ordering of segments, so aggregated turns
        read left-to-right. Transcription runs via ``transcribe_async`` and never
        stalls the VAD loop. Runs until cancelled.
        """
        assert self._speech_segment_queue is not None and self._transcript_queue is not None

        logger.info("STT worker loop started")
        try:
            while self._is_running:
                segment = await self._speech_segment_queue.get()
                try:
                    text = await self.stt.transcribe_async(segment)
                    if text:
                        await self._transcript_queue.put(text)
                        await self.event_bus.publish("stt.segment_transcribed", {"text": text})
                        logger.info("Segment transcribed: %s", text)
                except Exception as e:  # pragma: no cover - defensive
                    logger.exception("STT worker error: %s", e)
                finally:
                    self._pending_stt = max(0, self._pending_stt - 1)
        except asyncio.CancelledError:
            logger.info("STT worker loop cancelled")
            raise

    # ---------------------------------------------------------- turn aggregation
    async def get_next_complete_turn(
        self, continuation_grace_period: Optional[float] = None
    ) -> str:
        """Aggregate consecutive segment transcripts into one complete turn.

        Blocks until the first transcript arrives, then keeps collecting while
        new transcripts appear within ``continuation_grace_period`` seconds. The
        turn is finalized only when the grace window elapses *and* the pipeline
        is idle (no active speech, no queued segment, nothing in flight), so a
        follow-up that is still being spoken or transcribed is never split off.

        Args:
            continuation_grace_period: Override for the configured grace window.

        Returns:
            The joined multi-part utterance (may be empty).
        """
        assert self._transcript_queue is not None
        grace = (
            self.continuation_grace_period
            if continuation_grace_period is None
            else continuation_grace_period
        )

        parts: List[str] = [await self._transcript_queue.get()]
        while True:
            try:
                nxt = await asyncio.wait_for(self._transcript_queue.get(), timeout=grace)
                parts.append(nxt)
            except asyncio.TimeoutError:
                if self._is_idle():
                    break
                # A segment is still being spoken or transcribed -> keep waiting.

        turn = " ".join(part.strip() for part in parts if part and part.strip())
        await self.event_bus.publish("audio.turn_completed", {"text": turn})
        return turn

    def _is_idle(self) -> bool:
        """True when no speech is active, no segment is queued, and no STT is in flight."""
        segment_queue_empty = (
            self._speech_segment_queue is None or self._speech_segment_queue.empty()
        )
        return (not self._in_speech) and self._pending_stt == 0 and segment_queue_empty

    # ------------------------------------------------------------------ downstream
    async def process_utterance(self, text: str) -> Optional[str]:
        """Handle a finalized user turn.

        This is the seam where the Phase-3 LLM/intent router will plug in. For
        now it simply surfaces the completed turn.
        """
        logger.info("USER TURN: %s", text)
        print(f"[TURN] {text}")
        return None
