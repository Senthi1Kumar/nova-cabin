"""The cabin TTS provider (Phonon, Kokoro, cloud) as a Pipecat ``TTSService``.

    TTSSpeakFrame(text) -> CabinTTSService -> TTSStartedFrame, TTSAudioRawFrame..., TTSStoppedFrame

A provider with ``synth_stream`` gives one audio frame per chunk as it is generated; any other provider
gives one frame per sentence. Frames are PCM16 mono at ``TTS_SR`` (what every provider returns). Each frame
carries the provider's word timings (``words``), the sentence it belongs to (``sentence``) and whether it
is the sentence's first chunk (``first``), which the player sink hands to the engine for lip sync.
"""
from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Callable

from pipecat.frames.frames import ErrorFrame, Frame, TTSAudioRawFrame, TTSStoppedFrame
from pipecat.services.settings import TTSSettings
from pipecat.services.tts_service import TTSService

from ..audio import TTS_SR
from ..brain.short_tts import SHORT_TTS_CUT

log = logging.getLogger("pipeline.tts")

# on_error(text, error, first): ``first`` is True when the sentence produced no audio; ``error`` is None when
# the provider was already written off and the sentence is only being passed on.
ErrorHook = Callable[[str, Exception | None, bool], None]


class CabinTTSService(TTSService):
    def __init__(self, provider, *, on_error: ErrorHook | None = None, **kwargs) -> None:
        # A silent context is expected (a failed provider, a sentence with nothing to say), so the base class
        # must not write the service off after a few of them.
        super().__init__(push_start_frame=True, push_stop_frames=False, sample_rate=TTS_SR,
                         max_consecutive_zero_audio_contexts=0, skip_text_types=[SHORT_TTS_CUT],
                         settings=TTSSettings(model=None, voice=None, language=None), **kwargs)
        self._provider = provider
        self._on_error = on_error
        self.failed = False

    def can_generate_metrics(self) -> bool:
        return True

    async def run_tts(self, text: str, context_id: str) -> AsyncGenerator[Frame | None, None]:
        if self.failed:
            self._report(text, None, True)
            yield TTSStoppedFrame(context_id=context_id)
            await self.remove_audio_context(context_id)
            return
        first = True
        stream = getattr(self._provider, "synth_stream", None)
        stream = stream(text) if stream is not None else None
        try:
            if stream is not None:
                async for speech in stream:
                    frame = self._frame(speech, text, context_id, first)
                    if frame is None:
                        continue
                    if first:
                        await self.stop_ttfb_metrics()
                    first = False
                    yield frame
            else:
                speech = await self._provider.synth(text)
                frame = self._frame(speech, text, context_id, True)
                if frame is not None:
                    await self.stop_ttfb_metrics()
                    first = False
                    yield frame
        except Exception as e:                                       # noqa: BLE001
            if first:
                self.failed = True
                log.warning("tts failed: %s", e)
                self._report(text, e, True)
            else:
                log.warning("tts stream failed: %s", e)
                self._report(text, e, False)
            yield ErrorFrame(error=f"TTS provider failed: {str(e)[:120]}")
        finally:
            aclose = getattr(stream, "aclose", None)
            if aclose is not None:
                await aclose()
            await self.stop_ttfb_metrics()
        yield TTSStoppedFrame(context_id=context_id)
        if first:                                                    # no audio: the base class would wait it out
            await self.remove_audio_context(context_id)

    @staticmethod
    def _frame(speech, text: str, context_id: str, first: bool) -> TTSAudioRawFrame | None:
        if not speech.pcm16:
            return None
        frame = TTSAudioRawFrame(speech.pcm16, TTS_SR, 1, context_id=context_id)
        frame.words, frame.sentence, frame.first = speech.words, text, first
        return frame

    def _report(self, text: str, error: Exception | None, first: bool) -> None:
        if self._on_error is not None:
            try:
                self._on_error(text, error, first)
            except Exception:                                        # noqa: BLE001
                log.exception("tts error hook failed")


__all__ = ["CabinTTSService"]
