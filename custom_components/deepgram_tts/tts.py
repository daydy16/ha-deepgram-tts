"""Deepgram TTS platform for Home Assistant."""

from __future__ import annotations

import logging
import re
from typing import Any

from homeassistant.components.tts import (
    ATTR_VOICE,
    TextToSpeechEntity,
    Voice,
    TTSAudioRequest,
    TTSAudioResponse,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import DeepgramTTSApiClient
from .const import DOMAIN
from .stream_processor import DeepgramStreamProcessor

from homeassistant.exceptions import HomeAssistantError

_LOGGER = logging.getLogger(__name__)

async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Deepgram TTS platform."""
    client = hass.data[DOMAIN][config_entry.entry_id]["client"]
    processor = hass.data[DOMAIN][config_entry.entry_id]["processor"]
    async_add_entities([DeepgramTtsEntity(config_entry, client, processor)])

async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up the Deepgram TTS platform."""
    return True

class DeepgramTtsEntity(TextToSpeechEntity):
    """Representation of a Deepgram TTS entity."""

    def __init__(self, config_entry: ConfigEntry, client: DeepgramTTSApiClient, processor: DeepgramStreamProcessor) -> None:
        """Initialize the Deepgram TTS entity."""
        self._config_entry = config_entry
        self._client = client
        self._processor = processor
        self._attr_name = "Deepgram TTS"
        self._attr_unique_id = config_entry.entry_id

        # Leer valores por defecto desde options o data
        self._default_voice = config_entry.options.get("voice", config_entry.data.get("voice", "aura-2-thalia-en"))
        if not self._default_voice or self._default_voice.strip() == "":
            self._default_voice = "aura-2-thalia-en"
        self._default_language = config_entry.options.get("language", config_entry.data.get("language", "en"))

    @property
    def default_language(self) -> str:
        """Return the default language."""
        return self._config_entry.options.get("language", self._config_entry.data.get("language", "en"))

    @property
    def supported_languages(self) -> list[str]:
        """Return list of supported languages (idiomas base únicos de los modelos)."""
        models = getattr(self._client, "_models_cache", [])
        languages = set()
        for model in models:
            for lang in model.get("languages", []):
                base = lang.split("_")[0]
                languages.add(base)
        return sorted(languages) if languages else [self.default_language]

    @property
    def supported_options(self) -> list[str]:
        """Return a list of supported options."""
        return [ATTR_VOICE]

    @property
    def default_options(self) -> dict[str, Any]:
        """Return a dict including default options."""
        voice = self._config_entry.options.get("voice", self._config_entry.data.get("voice", "aura-2-thalia-en"))
        # Ensure voice is not empty
        if not voice or voice.strip() == "":
            voice = "aura-2-thalia-en"
        return {
            ATTR_VOICE: voice
        }

    def _configured_voice(self) -> str | None:
        """Voice chosen in the integration options (or initial setup)."""
        voice = self._config_entry.options.get(
            "voice", self._config_entry.data.get("voice")
        )
        return voice.strip() if voice and voice.strip() else None

    def _resolve_voice(self, options: dict[str, Any] | None, language: str | None) -> str:
        """Pick the voice: explicit option > configured voice > first voice for the language."""
        if options and (voice := options.get(ATTR_VOICE)) and str(voice).strip():
            return str(voice).strip()
        if voice := self._configured_voice():
            return voice
        if language and (voices := self.async_get_supported_voices(language)):
            return voices[0].voice_id
        return "aura-2-thalia-en"

    @callback
    def async_get_supported_voices(self, language: str) -> list[Voice] | None:
        """Return a list of supported voices for a language base."""
        models = getattr(self._client, "_models_cache", [])
        base = _base_language(language)
        voices = [
            Voice(model["canonical_name"], model["name"])
            for model in models
            if any(_base_language(lang) == base for lang in model.get("languages", []))
        ]
        return voices or None

    async def async_get_tts_audio(
        self,
        message: str,
        language: str,
        options: dict[str, Any] | None = None,
    ) -> tuple[str, bytes] | None:
        """Load TTS from Deepgram in one request (used for non-streaming calls)."""
        voice = self._resolve_voice(options, language)
        try:
            audio_bytes = await self._client.async_synthesize_speech(
                text=message,
                model=voice,
            )
        except Exception as exc:
            _LOGGER.error("Error in Deepgram TTS synthesis: %s", exc)
            raise HomeAssistantError(
                f"Failed to synthesize speech with Deepgram: {exc}"
            ) from exc
        return "mp3", audio_bytes

    async def async_stream_tts_audio(self, request: TTSAudioRequest) -> TTSAudioResponse:
        """Stream TTS audio while the message text is still arriving."""
        voice = self._resolve_voice(request.options, request.language)
        _LOGGER.debug("Streaming TTS with voice %s", voice)
        audio_generator = self._processor.async_process_stream(
            request.message_gen, model=voice
        )
        return TTSAudioResponse(extension="mp3", data_gen=audio_generator)


def _base_language(language: str) -> str:
    """'de-DE' / 'de_DE' / 'de' -> 'de'."""
    return re.split(r"[-_]", language, maxsplit=1)[0].lower()
