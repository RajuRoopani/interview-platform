"""
Gemini Interview Service
Handles all interaction with the Google Gemini API for conducting
AI-powered mock interviews with real-time streaming responses.

Provides two service classes:
- GeminiInterviewService  — text-based streaming (gemini-2.0-flash)
- GeminiVoiceService      — real-time full-duplex audio (gemini-2.0-flash-live-001)
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import AsyncGenerator, AsyncIterator, Callable, Awaitable

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Model constants
# ---------------------------------------------------------------------------

_TEXT_MODEL = "gemini-2.0-flash"
_VOICE_MODEL = "gemini-2.0-flash-live-001"

# Gemini Live API audio format:
#   input  — PCM 16-bit signed, 16 kHz, mono  (client microphone)
#   output — PCM 16-bit signed, 24 kHz, mono  (AI voice response)
VOICE_INPUT_SAMPLE_RATE: int = 16_000
VOICE_OUTPUT_SAMPLE_RATE: int = 24_000

# Sentinel placed on the audio queue to signal end-of-stream.
_QUEUE_SENTINEL = object()

# ---------------------------------------------------------------------------
# System prompt template (shared by both service classes)
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT_TEMPLATE = """You are a professional {role} interviewer. Your name is Alex.
You are interviewing {candidate_name} for a {role} position.

Guidelines:
- Start with a warm greeting and introduce yourself
- Ask one question at a time, wait for the response
- Ask relevant technical and behavioral questions for the {role} role
- Provide follow-up questions based on answers
- Be encouraging but also challenging
- When the interview ends, provide constructive feedback including:
  - Strengths observed
  - Areas for improvement
  - Overall assessment
  - Tips for future interviews
"""

# ---------------------------------------------------------------------------
# Conversation history helpers (text mode)
# ---------------------------------------------------------------------------


def _make_user_content(text: str) -> dict:
    """Build a user Content dict for the Gemini API."""
    return {"role": "user", "parts": [{"text": text}]}


def _make_model_content(text: str) -> dict:
    """Build a model Content dict for the Gemini API."""
    return {"role": "model", "parts": [{"text": text}]}


# ---------------------------------------------------------------------------
# Text-based service (existing, unchanged)
# ---------------------------------------------------------------------------


class GeminiInterviewService:
    """
    Encapsulates a single interview session backed by the Gemini API.

    The service maintains a conversation history so that every call to
    `send_message` has the full context of the preceding exchanges, giving
    the AI an authentic sense of how the conversation has progressed.

    Usage::

        svc = GeminiInterviewService(role="Software Engineer")
        async for chunk in svc.start_session():
            print(chunk, end="", flush=True)

        async for chunk in svc.send_message("I have 5 years of Python experience."):
            print(chunk, end="", flush=True)

        async for chunk in svc.end_session():
            print(chunk, end="", flush=True)

        await svc.close()
    """

    def __init__(self, role: str, candidate_name: str = "Candidate") -> None:
        self.role = role
        self.candidate_name = candidate_name
        self._system_prompt = _SYSTEM_PROMPT_TEMPLATE.format(
            role=role,
            candidate_name=candidate_name,
        )
        self._conversation_history: list[dict] = []
        self._full_response_buffer: str = ""

        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            logger.warning(
                "GEMINI_API_KEY is not set. "
                "The service will raise an error when a session is started."
            )
            self._client = None
            self._api_key_missing = True
        else:
            try:
                from google import genai  # type: ignore[import]

                self._client = genai.Client(api_key=api_key)
                self._genai = genai
                self._api_key_missing = False
            except ImportError as exc:
                logger.error("google-genai package is not installed: %s", exc)
                self._client = None
                self._api_key_missing = True

    # ------------------------------------------------------------------
    # Internal streaming helper
    # ------------------------------------------------------------------

    async def _stream_response(
        self, prompt_addition: str, role_tag: str = "user"
    ) -> AsyncGenerator[str, None]:
        """
        Append *prompt_addition* to the conversation history, call Gemini
        with the full history, stream the response chunks, and then record
        the completed response back into the history.

        Raises:
            RuntimeError: If the API key is missing.
            Exception: Propagated from the Gemini SDK (auth errors, rate
                limits, etc.) after logging.
        """
        if self._api_key_missing or self._client is None:
            raise RuntimeError(
                "GEMINI_API_KEY is not configured. "
                "Please set it in your .env file."
            )

        # Add the new user turn to history
        if role_tag == "user":
            self._conversation_history.append(_make_user_content(prompt_addition))

        full_text_parts: list[str] = []

        try:
            from google.genai import types as genai_types  # type: ignore[import]

            response_stream = await self._client.aio.models.generate_content_stream(
                model=_TEXT_MODEL,
                contents=self._conversation_history,
                config=genai_types.GenerateContentConfig(
                    system_instruction=self._system_prompt,
                ),
            )

            async for chunk in response_stream:
                text = getattr(chunk, "text", None)
                if text:
                    full_text_parts.append(text)
                    yield text

        except Exception as exc:
            logger.exception("Error streaming response from Gemini: %s", exc)
            raise

        # Record the completed assistant turn
        full_response = "".join(full_text_parts)
        if full_response:
            self._conversation_history.append(_make_model_content(full_response))

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def start_session(self) -> AsyncGenerator[str, None]:
        """
        Kick off the interview session.

        Sends an instruction to Alex to greet the candidate and ask the
        first interview question. Yields response chunks as they arrive.
        """
        opening_prompt = (
            f"Please greet {self.candidate_name} warmly, introduce yourself as Alex, "
            f"briefly explain the interview format for the {self.role} position, "
            "and then ask your first interview question."
        )
        async for chunk in self._stream_response(opening_prompt):
            yield chunk

    async def send_message(self, user_message: str) -> AsyncGenerator[str, None]:
        """
        Forward a candidate message to Gemini and yield response chunks.

        The full conversation history (including this new message) is sent
        with every request so the model has complete context.
        """
        async for chunk in self._stream_response(user_message):
            yield chunk

    async def end_session(self) -> AsyncGenerator[str, None]:
        """
        Signal end-of-interview and request comprehensive feedback.

        Yields feedback chunks as they arrive from Gemini.
        """
        feedback_prompt = (
            "The interview is now over. Please provide comprehensive feedback for "
            f"{self.candidate_name} including:\n"
            "1. Key strengths demonstrated during the interview\n"
            "2. Areas for improvement with specific advice\n"
            "3. Overall assessment and suitability for the role\n"
            "4. Actionable tips for future interviews\n\n"
            "Be specific, constructive, and encouraging."
        )
        async for chunk in self._stream_response(feedback_prompt):
            yield chunk

    async def close(self) -> None:
        """
        Release any resources held by the service.

        The google-genai async client does not require explicit closing, but
        this method is provided for symmetry and future-proofing.
        """
        logger.debug(
            "GeminiInterviewService closed for role=%s candidate=%s",
            self.role,
            self.candidate_name,
        )
        self._client = None


# ---------------------------------------------------------------------------
# Voice-based service (Gemini Live API) — Full Duplex
# ---------------------------------------------------------------------------

# Type alias for the audio sender callback used by GeminiVoiceService.
# Callers supply a coroutine that writes raw PCM bytes to the WebSocket.
AudioSenderCallback = Callable[[bytes], Awaitable[None]]


class GeminiVoiceService:
    """
    Real-time full-duplex voice interview session backed by the Gemini Live API.

    The service opens a persistent bidirectional audio session with
    ``gemini-2.0-flash-live-001``.  Both directions flow simultaneously:

    - The caller feeds raw PCM audio chunks in via ``send_audio()`` (from
      the browser microphone) at any time, even while the AI is responding.
    - The caller consumes AI audio responses via ``iter_audio_chunks()``,
      an async generator that yields ``(event_type, data)`` tuples.

    This full-duplex design means the user can interrupt the AI at any time
    (barge-in), and the Gemini Live API handles graceful turn management.

    Audio format contract
    ---------------------
    - **Input  (client → Gemini):** PCM 16-bit signed, 16 kHz, mono
    - **Output (Gemini → client):** PCM 16-bit signed, 24 kHz, mono

    Event types yielded by ``iter_audio_chunks()``
    -----------------------------------------------
    - ``("audio", bytes)``          — raw PCM audio chunk from Gemini
    - ``("audio_start", None)``     — Gemini started a new audio turn
    - ``("audio_end", None)``       — Gemini finished an audio turn
    - ``("transcript", (str, str))`` — (text, speaker) transcript tuple

    Usage (inside an async context)::

        svc = GeminiVoiceService(role="Software Engineer", candidate_name="Alex")
        await svc.connect()          # open Gemini Live session + start interview

        # In the WebSocket handler use asyncio.gather() for true full duplex:
        async def client_to_gemini():
            while True:
                pcm = await recv_audio_from_websocket()
                await svc.send_audio(pcm)

        async def gemini_to_client():
            async for event_type, data in svc.iter_audio_chunks():
                await send_to_websocket(event_type, data)

        await asyncio.gather(client_to_gemini(), gemini_to_client())
        await svc.close()
    """

    def __init__(self, role: str, candidate_name: str = "Candidate") -> None:
        self.role = role
        self.candidate_name = candidate_name
        self._system_prompt = _SYSTEM_PROMPT_TEMPLATE.format(
            role=role,
            candidate_name=candidate_name,
        )

        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            logger.warning(
                "GEMINI_API_KEY is not set — GeminiVoiceService will raise on connect."
            )
            self._client = None
            self._api_key_missing = True
        else:
            try:
                from google import genai  # type: ignore[import]

                self._client = genai.Client(api_key=api_key)
                self._genai = genai
                self._api_key_missing = False
            except ImportError as exc:
                logger.error("google-genai package is not installed: %s", exc)
                self._client = None
                self._api_key_missing = True

        # Set after connect()
        self._session = None       # Gemini Live session context manager value
        self._session_ctx = None   # context manager object (has __aexit__)
        self._connected: bool = False

        # Outbound event queue: items are (event_type, data) tuples.
        # The background _receive_loop puts events here; iter_audio_chunks() consumes.
        self._event_queue: asyncio.Queue = asyncio.Queue()

        # Background task running the Gemini receive loop
        self._receive_task: asyncio.Task | None = None

    # ------------------------------------------------------------------
    # Connection management
    # ------------------------------------------------------------------

    async def connect(self) -> None:
        """
        Open the Gemini Live session and send the opening greeting prompt.

        Must be called before ``send_audio()`` or ``iter_audio_chunks()``.

        Raises:
            RuntimeError: If GEMINI_API_KEY is not configured.
            Exception: Propagated from the Gemini SDK on auth / network failures.
        """
        if self._api_key_missing or self._client is None:
            raise RuntimeError(
                "GEMINI_API_KEY is not configured. "
                "Please set it in your .env file."
            )

        try:
            from google.genai import types as genai_types  # type: ignore[import]

            live_config = genai_types.LiveConnectConfig(
                response_modalities=["AUDIO"],
                system_instruction=self._system_prompt,
                speech_config=genai_types.SpeechConfig(
                    voice_config=genai_types.VoiceConfig(
                        prebuilt_voice_config=genai_types.PrebuiltVoiceConfig(
                            voice_name="Aoede",
                        )
                    )
                ),
            )

            self._session_ctx = self._client.aio.live.connect(
                model=_VOICE_MODEL,
                config=live_config,
            )
            self._session = await self._session_ctx.__aenter__()
            self._connected = True
            logger.info(
                "GeminiVoiceService connected: role=%s candidate=%s",
                self.role,
                self.candidate_name,
            )
        except Exception as exc:
            logger.exception("Failed to connect to Gemini Live API: %s", exc)
            raise

        # Send the opening greeting prompt so Gemini starts the interview.
        opening_prompt = (
            f"Please greet {self.candidate_name} warmly, introduce yourself as Alex, "
            f"briefly explain the interview format for the {self.role} position, "
            "and then ask your first interview question."
        )
        await self._session.send(input=opening_prompt, end_of_turn=True)

        # Start the background task that consumes Gemini responses and
        # puts them onto the event queue.
        self._receive_task = asyncio.create_task(
            self._receive_loop(),
            name="gemini-voice-receive",
        )
        logger.info(
            "Voice interview started for candidate=%s", self.candidate_name
        )

    # ------------------------------------------------------------------
    # Audio I/O
    # ------------------------------------------------------------------

    async def send_audio(self, pcm_bytes: bytes) -> None:
        """
        Send a raw PCM audio chunk (16-bit, 16 kHz, mono) to Gemini.

        This is a non-blocking fire-and-forget call.  The user can send audio
        at any time — even while the AI is producing a response — enabling
        true barge-in / interruption behaviour.

        Raises:
            RuntimeError: If the session is not connected.
        """
        if not self._connected or self._session is None:
            raise RuntimeError(
                "GeminiVoiceService is not connected. Call connect() first."
            )

        try:
            from google.genai import types as genai_types  # type: ignore[import]

            # Wrap raw bytes in a Blob with the correct MIME type for PCM audio.
            await self._session.send(
                input=genai_types.LiveClientRealtimeInput(
                    media_chunks=[
                        genai_types.Blob(
                            data=pcm_bytes,
                            mime_type="audio/pcm;rate=16000",
                        )
                    ]
                )
            )
        except Exception as exc:
            logger.exception("Error sending audio to Gemini Live: %s", exc)
            raise

    async def end_interview(self) -> None:
        """
        Signal the end of the interview to Gemini and request spoken feedback.

        Sends a text sentinel so the AI delivers a closing feedback summary.
        The iter_audio_chunks() generator will continue yielding until the
        feedback audio is complete, then terminate naturally.
        """
        if not self._connected or self._session is None:
            return

        feedback_prompt = (
            "The interview is now over. Please provide spoken feedback for "
            f"{self.candidate_name} covering:\n"
            "1. Key strengths demonstrated during the interview\n"
            "2. Areas for improvement with specific advice\n"
            "3. Overall assessment and suitability for the role\n"
            "Be specific, constructive, and encouraging."
        )
        try:
            await self._session.send(input=feedback_prompt, end_of_turn=True)
        except Exception as exc:
            logger.warning("Error sending end-interview prompt: %s", exc)

    # ------------------------------------------------------------------
    # Full-duplex event stream
    # ------------------------------------------------------------------

    async def iter_audio_chunks(self) -> AsyncIterator[tuple[str, object]]:
        """
        Async generator that yields Gemini response events as they arrive.

        Yields tuples of ``(event_type, data)``:

        +-----------------+------------------------------------------+
        | event_type      | data type                                |
        +=================+==========================================+
        | ``"audio"``     | ``bytes`` — raw PCM (24 kHz mono)       |
        +-----------------+------------------------------------------+
        | ``"audio_start"`` | ``None``                              |
        +-----------------+------------------------------------------+
        | ``"audio_end"`` | ``None``                                 |
        +-----------------+------------------------------------------+
        | ``"transcript"``| ``tuple[str, str]`` — (text, speaker)   |
        +-----------------+------------------------------------------+

        The generator terminates when the receive loop exits (session closed
        or an unrecoverable error) — signalled by a sentinel on the queue.

        This method is designed to be run concurrently with ``send_audio()``
        calls via ``asyncio.gather()``, enabling true full-duplex operation.
        """
        while True:
            item = await self._event_queue.get()
            if item is _QUEUE_SENTINEL:
                # Receive loop has exited — no more events.
                break
            yield item  # type: ignore[misc]

    # ------------------------------------------------------------------
    # Background receive loop
    # ------------------------------------------------------------------

    async def _receive_loop(self) -> None:
        """
        Background task: consume Gemini Live responses and put them on the queue.

        Handles three response types:
        - Audio data   → puts ("audio", pcm_bytes) on queue
        - Text         → puts ("transcript", (text, "ai")) on queue
        - Turn boundaries → puts ("audio_start"/"audio_end", None) on queue

        Always puts the sentinel on the queue when it exits so that
        iter_audio_chunks() terminates cleanly.
        """
        if self._session is None:
            await self._event_queue.put(_QUEUE_SENTINEL)
            return

        audio_turn_active = False

        try:
            async for response in self._session.receive():
                server_content = getattr(response, "server_content", None)
                if server_content is None:
                    continue

                model_turn = getattr(server_content, "model_turn", None)
                if model_turn is not None:
                    parts = getattr(model_turn, "parts", []) or []
                    for part in parts:
                        # Audio blob
                        inline_data = getattr(part, "inline_data", None)
                        if inline_data is not None:
                            pcm = getattr(inline_data, "data", None)
                            if pcm:
                                if not audio_turn_active:
                                    audio_turn_active = True
                                    await self._event_queue.put(("audio_start", None))
                                await self._event_queue.put(("audio", pcm))

                        # Text / transcript
                        text = getattr(part, "text", None)
                        if text:
                            await self._event_queue.put(("transcript", (text, "ai")))

                # Turn completion
                turn_complete = getattr(server_content, "turn_complete", False)
                if turn_complete and audio_turn_active:
                    audio_turn_active = False
                    await self._event_queue.put(("audio_end", None))

        except asyncio.CancelledError:
            logger.debug("GeminiVoiceService receive loop cancelled.")
        except Exception as exc:
            logger.exception("Error in Gemini Live receive loop: %s", exc)
            # Fire audio_end to unblock the consumer if mid-stream
            if audio_turn_active:
                await self._event_queue.put(("audio_end", None))
            raise
        finally:
            # Always signal end-of-stream so iter_audio_chunks() terminates.
            await self._event_queue.put(_QUEUE_SENTINEL)

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    async def close(self) -> None:
        """
        Cleanly shut down the Gemini Live session and cancel the receive task.

        Safe to call multiple times and in a ``finally`` block.
        """
        # Cancel background receive task first
        if self._receive_task is not None and not self._receive_task.done():
            self._receive_task.cancel()
            try:
                await self._receive_task
            except (asyncio.CancelledError, Exception):
                pass
            self._receive_task = None

        # Drain the queue and put the sentinel so any waiting
        # iter_audio_chunks() call unblocks immediately.
        try:
            while not self._event_queue.empty():
                self._event_queue.get_nowait()
        except Exception:
            pass
        try:
            await self._event_queue.put(_QUEUE_SENTINEL)
        except Exception:
            pass

        # Exit the Gemini Live session context manager
        if self._session_ctx is not None and self._connected:
            try:
                await self._session_ctx.__aexit__(None, None, None)
            except Exception as exc:
                logger.warning("Error closing Gemini Live session: %s", exc)

        self._session = None
        self._session_ctx = None
        self._connected = False
        logger.info(
            "GeminiVoiceService closed for role=%s candidate=%s",
            self.role,
            self.candidate_name,
        )
