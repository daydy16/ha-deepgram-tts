"""Sentence-wise streaming synthesis for Deepgram TTS.

Text arrives from Home Assistant as a stream of LLM tokens. It is split into
sentences while it streams in; every sentence is sent to Deepgram as soon as
it is complete (a few in parallel), and the resulting MP3 fragments are
yielded in order. The first sentence can therefore play while the language
model is still writing the rest of the answer.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncGenerator, AsyncIterable

from sentence_stream import SentenceBoundaryDetector

_LOGGER = logging.getLogger(__name__)

# How many sentences may be synthesized at the same time. Audio is still
# yielded strictly in sentence order.
MAX_PARALLEL_REQUESTS = 3


def remove_incompatible_characters(text: str) -> str:
    """Drop markdown emphasis that would otherwise be read out."""
    return text.replace("*", "")


# A "sentence" ending like this is almost certainly not finished: an ordinal
# or date ("am 3. Dezember", "the 2. item"), a single initial ("z. B.",
# "J. Smith") or a common abbreviation. Splitting there makes the voice pause
# and read the number as a cardinal, so such pieces are joined with the next.
_MID_SENTENCE_END = re.compile(
    r"(?:\d|\b\w|\b(?:bzw|ca|Nr|Dr|Prof|St|Str|usw|etc|ggf|evtl|inkl|vgl|bspw"
    r"|Mio|Mrd|Std|Min|Sek|Jh|Mr|Mrs|Ms|vs|approx|No))\.$",
    re.IGNORECASE,
)


def _ends_mid_sentence(text: str) -> bool:
    return bool(_MID_SENTENCE_END.search(text))


def strip_id3(mp3_bytes: bytes) -> bytes:
    """Remove a leading ID3v2 tag so MP3 fragments can be concatenated."""
    if len(mp3_bytes) < 10 or mp3_bytes[:3] != b"ID3":
        return mp3_bytes
    size_bytes = mp3_bytes[6:10]
    # ID3v2 sizes are "syncsafe" integers: 7 bits per byte.
    size = (
        (size_bytes[0] << 21)
        | (size_bytes[1] << 14)
        | (size_bytes[2] << 7)
        | size_bytes[3]
    )
    footer = 10 if mp3_bytes[5] & 0x10 else 0
    return mp3_bytes[10 + size + footer :]


class DeepgramStreamProcessor:
    """Turn a text stream into a stream of MP3 audio."""

    def __init__(self, client: object) -> None:
        self._client = client

    async def _sentences(
        self, text_stream: AsyncIterable[str]
    ) -> AsyncGenerator[str]:
        """Yield complete sentences as soon as they appear in the text stream."""
        detector = SentenceBoundaryDetector()
        held = ""
        async for chunk in text_stream:
            for sentence in detector.add_chunk(remove_incompatible_characters(chunk)):
                if not (sentence := sentence.strip()):
                    continue
                held = f"{held} {sentence}" if held else sentence
                if not _ends_mid_sentence(held):
                    yield held
                    held = ""
        rest = (detector.finish() or "").strip()
        if final := " ".join(part for part in (held, rest) if part):
            yield final

    async def async_process_stream(
        self, text_stream: AsyncIterable[str], model: str
    ) -> AsyncGenerator[bytes]:
        """Synthesize each sentence and yield the audio in order.

        Errors from Deepgram are raised instead of being skipped, so a failing
        engine (e.g. no credits left) shows up as a pipeline error rather than
        as silence.
        """
        semaphore = asyncio.Semaphore(MAX_PARALLEL_REQUESTS)
        queue: asyncio.Queue[asyncio.Task[bytes] | None] = asyncio.Queue()
        tasks: list[asyncio.Task[bytes]] = []

        async def synthesize(sentence: str) -> bytes:
            async with semaphore:
                _LOGGER.debug("Synthesizing sentence: %s", sentence)
                return await self._client.async_synthesize_speech(
                    text=sentence, model=model, encoding="mp3"
                )

        async def produce() -> None:
            try:
                async for sentence in self._sentences(text_stream):
                    task = asyncio.create_task(synthesize(sentence))
                    tasks.append(task)
                    await queue.put(task)
            finally:
                await queue.put(None)

        producer = asyncio.create_task(produce())
        sentences_done = 0
        try:
            while (task := await queue.get()) is not None:
                audio = await task
                if not audio:
                    _LOGGER.warning("Deepgram returned empty audio for a sentence")
                    continue
                yield audio if sentences_done == 0 else strip_id3(audio)
                sentences_done += 1
            # Surface errors from reading the text stream.
            await producer
            if sentences_done == 0:
                _LOGGER.warning("No speakable text received for synthesis")
        finally:
            for pending in (producer, *tasks):
                if not pending.done():
                    pending.cancel()
