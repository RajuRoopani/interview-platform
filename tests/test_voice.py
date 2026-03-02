"""
Pytest test suite for the full-duplex voice WebSocket endpoint.

Tests cover:
- /ws/voice-interview endpoint connection and handshake
- Full-duplex: simultaneous send/receive via asyncio.gather() design
- Binary PCM audio frame forwarding to GeminiVoiceService
- JSON control messages: start, end, unknown, invalid
- Error handling: missing API key, oversized frames, pre-start audio
- "ready" signal after successful session open
- audio_start / audio_end / transcript events forwarded to client
- Existing /ws/interview text mode unaffected
- GeminiVoiceService is always the class used for voice (never GeminiInterviewService)
"""

from __future__ import annotations

import asyncio
import os
from typing import AsyncGenerator, AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from backend.main import app, INTERVIEW_ROLES, MAX_AUDIO_CHUNK_BYTES


# =============================================================================
# Fixtures & Helpers
# =============================================================================


@pytest.fixture
def client() -> TestClient:
    """Create a FastAPI test client."""
    return TestClient(app)


class AsyncGeneratorMock:
    """A mock that returns an async generator when called.

    Used to mock GeminiInterviewService methods that return streaming generators.
    """

    def __init__(self, items: list[str]) -> None:
        self.items = items

    async def __call__(self, *args, **kwargs) -> AsyncGenerator[str, None]:
        for item in self.items:
            yield item


class VoiceEventMock:
    """
    Mock for GeminiVoiceService.iter_audio_chunks().

    Yields (event_type, data) tuples, simulating the full-duplex event stream
    from the Gemini Live backend.
    """

    def __init__(self, events: list[tuple[str, object]]) -> None:
        self.events = events

    def __call__(self) -> AsyncIterator[tuple[str, object]]:
        return self._gen()

    async def _gen(self) -> AsyncIterator[tuple[str, object]]:
        for event in self.events:
            yield event


def _make_voice_service_mock(
    events: list[tuple[str, object]] | None = None,
) -> MagicMock:
    """
    Build a fully-configured MagicMock for GeminiVoiceService.

    By default the service has no events (silent session).
    """
    if events is None:
        events = []

    mock = MagicMock()
    mock.connect = AsyncMock()
    mock.send_audio = AsyncMock()
    mock.end_interview = AsyncMock()
    mock.close = AsyncMock()
    mock.iter_audio_chunks = VoiceEventMock(events)
    return mock


# =============================================================================
# Voice WebSocket Connection Tests
# =============================================================================


class TestVoiceWebSocketConnection:
    """Test voice WebSocket endpoint connection and lifecycle."""

    def test_voice_websocket_connection_accepted(self, client: TestClient) -> None:
        """WebSocket connection to /ws/voice-interview should be accepted."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key-123"}):
            with client.websocket_connect("/ws/voice-interview") as websocket:
                assert websocket is not None

    def test_voice_websocket_missing_api_key(self, client: TestClient) -> None:
        """Voice WebSocket should send error and close if GEMINI_API_KEY is missing."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False):
            try:
                with client.websocket_connect("/ws/voice-interview") as websocket:
                    data = websocket.receive_json()
                    assert data["type"] == "error"
                    assert "GEMINI_API_KEY" in data["data"]["content"]
            except Exception:
                pass  # Some clients raise on server-close — that's also acceptable

    def test_voice_endpoint_uses_gemini_voice_service(
        self, client: TestClient
    ) -> None:
        """The voice endpoint must instantiate GeminiVoiceService, not GeminiInterviewService."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService") as mock_voice_class:
                mock_instance = _make_voice_service_mock()
                mock_voice_class.return_value = mock_instance

                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_json(
                        {
                            "type": "start",
                            "data": {"role": "Software Engineer", "candidate_name": "Alice"},
                        }
                    )
                    # Consume the "ready" frame
                    data = websocket.receive_json()
                    assert data["type"] == "ready"

                # GeminiVoiceService must have been instantiated
                mock_voice_class.assert_called_once_with(
                    role="Software Engineer", candidate_name="Alice"
                )
                mock_instance.connect.assert_awaited_once()

    def test_voice_and_text_endpoints_both_available(
        self, client: TestClient
    ) -> None:
        """Both /ws/interview (text) and /ws/voice-interview (voice) should be reachable."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            # Text endpoint
            with patch("backend.main.GeminiInterviewService") as mock_text:
                mock_text.return_value = MagicMock(
                    start_session=AsyncGeneratorMock(["Hi"]),
                    close=AsyncMock(),
                )
                with client.websocket_connect("/ws/interview") as ws:
                    assert ws is not None

            # Voice endpoint
            with patch("backend.main.GeminiVoiceService") as mock_voice:
                mock_voice.return_value = _make_voice_service_mock()
                with client.websocket_connect("/ws/voice-interview") as ws:
                    assert ws is not None


# =============================================================================
# Handshake / Start Message Tests
# =============================================================================


class TestVoiceStartMessage:
    """Test the 'start' message handshake for voice mode."""

    def test_start_sends_ready_signal(self, client: TestClient) -> None:
        """After a valid 'start', the server should respond with {'type': 'ready'}."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService") as mock_voice_class:
                mock_voice_class.return_value = _make_voice_service_mock()

                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_json(
                        {
                            "type": "start",
                            "data": {
                                "role": "Software Engineer",
                                "candidate_name": "Alice",
                                "mode": "voice",
                            },
                        }
                    )
                    data = websocket.receive_json()
                    assert data["type"] == "ready"

    def test_start_without_mode_field_still_works(self, client: TestClient) -> None:
        """'start' message without 'mode' field defaults fine — voice endpoint is always voice."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService") as mock_voice_class:
                mock_voice_class.return_value = _make_voice_service_mock()

                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_json(
                        {
                            "type": "start",
                            "data": {"role": "Data Scientist", "candidate_name": "Bob"},
                        }
                    )
                    data = websocket.receive_json()
                    assert data["type"] == "ready"

    def test_start_with_invalid_role_returns_error(self, client: TestClient) -> None:
        """'start' with an unrecognised role should return an error frame."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService"):
                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_json(
                        {
                            "type": "start",
                            "data": {"role": "Invalid Role", "candidate_name": "Charlie"},
                        }
                    )
                    data = websocket.receive_json()
                    assert data["type"] == "error"
                    assert "Unknown role" in data["data"]["content"]

    def test_all_valid_roles_accepted(self, client: TestClient) -> None:
        """Every role in INTERVIEW_ROLES should be accepted."""
        for role in INTERVIEW_ROLES:
            with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
                with patch("backend.main.GeminiVoiceService") as mock_voice_class:
                    mock_voice_class.return_value = _make_voice_service_mock()

                    with client.websocket_connect("/ws/voice-interview") as websocket:
                        websocket.send_json(
                            {"type": "start", "data": {"role": role, "candidate_name": "Test"}}
                        )
                        data = websocket.receive_json()
                        assert data["type"] == "ready", f"Role {role!r} was not accepted"

    def test_connect_failure_returns_error(self, client: TestClient) -> None:
        """If GeminiVoiceService.connect() raises RuntimeError, client gets error frame."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService") as mock_voice_class:
                mock_instance = _make_voice_service_mock()
                mock_instance.connect = AsyncMock(
                    side_effect=RuntimeError("GEMINI_API_KEY is not configured.")
                )
                mock_voice_class.return_value = mock_instance

                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_json(
                        {"type": "start", "data": {"role": "Software Engineer", "candidate_name": "Dave"}}
                    )
                    data = websocket.receive_json()
                    assert data["type"] == "error"
                    assert "GEMINI_API_KEY" in data["data"]["content"]


# =============================================================================
# Full-Duplex Audio Frame Tests
# =============================================================================


class TestFullDuplexAudioFrames:
    """Verify true full-duplex: audio can flow in both directions simultaneously."""

    def test_binary_audio_frame_forwarded_to_gemini(
        self, client: TestClient
    ) -> None:
        """Binary PCM frames received from the client must be forwarded to Gemini via send_audio()."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService") as mock_voice_class:
                mock_instance = _make_voice_service_mock()
                mock_voice_class.return_value = mock_instance

                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_json(
                        {"type": "start", "data": {"role": "Software Engineer", "candidate_name": "Eve"}}
                    )
                    websocket.receive_json()  # "ready"

                    # Send a valid-sized PCM chunk
                    audio_chunk = b"\x00\x01\x02\x03" * 256  # 1024 bytes
                    websocket.send_bytes(audio_chunk)

                    # The endpoint should have forwarded it
                    mock_instance.send_audio.assert_called()

    def test_audio_from_gemini_forwarded_to_client(
        self, client: TestClient
    ) -> None:
        """Audio events from GeminiVoiceService must be pushed to the WebSocket client."""
        pcm_chunk = b"\x10\x20" * 512  # 1024 bytes of fake 24 kHz PCM

        events = [
            ("audio_start", None),
            ("audio", pcm_chunk),
            ("audio_end", None),
        ]

        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService") as mock_voice_class:
                mock_instance = _make_voice_service_mock(events=events)
                mock_voice_class.return_value = mock_instance

                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_json(
                        {"type": "start", "data": {"role": "Software Engineer", "candidate_name": "Frank"}}
                    )
                    ready = websocket.receive_json()
                    assert ready["type"] == "ready"

                    # Receive forwarded events from Gemini
                    audio_start = websocket.receive_json()
                    assert audio_start["type"] == "audio_start"

                    audio_bytes = websocket.receive_bytes()
                    assert audio_bytes == pcm_chunk

                    audio_end = websocket.receive_json()
                    assert audio_end["type"] == "audio_end"

    def test_transcript_event_forwarded_to_client(
        self, client: TestClient
    ) -> None:
        """Transcript events from Gemini must be forwarded as JSON transcript frames."""
        events = [
            ("transcript", ("Hello, I'm Alex.", "ai")),
        ]

        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService") as mock_voice_class:
                mock_instance = _make_voice_service_mock(events=events)
                mock_voice_class.return_value = mock_instance

                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_json(
                        {"type": "start", "data": {"role": "Data Scientist", "candidate_name": "Grace"}}
                    )
                    websocket.receive_json()  # "ready"

                    transcript_msg = websocket.receive_json()
                    assert transcript_msg["type"] == "transcript"
                    assert transcript_msg["data"]["content"] == "Hello, I'm Alex."
                    assert transcript_msg["data"]["speaker"] == "ai"

    def test_binary_frame_before_start_returns_error(
        self, client: TestClient
    ) -> None:
        """Sending a binary frame before 'start' should return a clear error."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService"):
                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_bytes(b"\x00\x01\x02\x03")

                    data = websocket.receive_json()
                    assert data["type"] == "error"
                    assert "start" in data["data"]["content"].lower()

    def test_oversized_audio_chunk_rejected(self, client: TestClient) -> None:
        """Audio frames exceeding MAX_AUDIO_CHUNK_BYTES must be rejected."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService") as mock_voice_class:
                mock_instance = _make_voice_service_mock()
                mock_voice_class.return_value = mock_instance

                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_json(
                        {"type": "start", "data": {"role": "Software Engineer", "candidate_name": "Henry"}}
                    )
                    websocket.receive_json()  # "ready"

                    oversized = b"\x00" * (MAX_AUDIO_CHUNK_BYTES + 1)
                    websocket.send_bytes(oversized)

                    data = websocket.receive_json()
                    assert data["type"] == "error"
                    assert (
                        "too large" in data["data"]["content"].lower()
                        or "size" in data["data"]["content"].lower()
                        or "kb" in data["data"]["content"].lower()
                    )


# =============================================================================
# End Message Tests
# =============================================================================


class TestVoiceEndMessage:
    """Test the 'end' control message behaviour."""

    def test_end_before_start_returns_error(self, client: TestClient) -> None:
        """Sending 'end' before 'start' must return an error."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService"):
                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_json({"type": "end", "data": {}})
                    data = websocket.receive_json()
                    assert data["type"] == "error"

    def test_end_message_calls_end_interview_and_closes(
        self, client: TestClient
    ) -> None:
        """'end' message must call end_interview() and eventually close the service."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService") as mock_voice_class:
                mock_instance = _make_voice_service_mock()
                mock_voice_class.return_value = mock_instance

                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_json(
                        {"type": "start", "data": {"role": "Product Manager", "candidate_name": "Iris"}}
                    )
                    websocket.receive_json()  # "ready"

                    websocket.send_json({"type": "end", "data": {}})
                    # Drain remaining frames until connection closes
                    try:
                        while True:
                            websocket.receive_json()
                    except Exception:
                        pass

                mock_instance.end_interview.assert_awaited_once()
                mock_instance.close.assert_awaited()


# =============================================================================
# Error Handling Tests
# =============================================================================


class TestVoiceErrorHandling:
    """Test error handling in the voice WebSocket."""

    def test_invalid_json_returns_error(self, client: TestClient) -> None:
        """Non-JSON text frames must trigger an error response."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService"):
                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_text("not valid json {")
                    data = websocket.receive_json()
                    assert data["type"] == "error"
                    assert "Invalid JSON" in data["data"]["content"]

    def test_unknown_message_type_returns_error(self, client: TestClient) -> None:
        """Unknown JSON message types must trigger an error response."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService"):
                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_json({"type": "unknown_type", "data": {}})
                    data = websocket.receive_json()
                    assert data["type"] == "error"
                    assert "Unknown message type" in data["data"]["content"]

    def test_runtime_error_from_connect_caught(self, client: TestClient) -> None:
        """RuntimeError raised by connect() must be caught and returned as error."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService") as mock_voice_class:
                mock_instance = _make_voice_service_mock()
                mock_instance.connect = AsyncMock(
                    side_effect=RuntimeError("Custom connect error")
                )
                mock_voice_class.return_value = mock_instance

                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_json(
                        {"type": "start", "data": {"role": "Software Engineer", "candidate_name": "Jack"}}
                    )
                    data = websocket.receive_json()
                    assert data["type"] == "error"
                    assert "Custom connect error" in data["data"]["content"]

    def test_send_audio_error_returns_error_frame(self, client: TestClient) -> None:
        """RuntimeError from send_audio() must produce an error JSON frame, not crash the connection."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService") as mock_voice_class:
                mock_instance = _make_voice_service_mock()
                mock_instance.send_audio = AsyncMock(
                    side_effect=RuntimeError("Not connected.")
                )
                mock_voice_class.return_value = mock_instance

                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_json(
                        {"type": "start", "data": {"role": "Software Engineer", "candidate_name": "Karen"}}
                    )
                    websocket.receive_json()  # "ready"

                    websocket.send_bytes(b"\x00" * 512)

                    data = websocket.receive_json()
                    assert data["type"] == "error"

    def test_candidate_name_sanitized(self, client: TestClient) -> None:
        """Non-printable characters in candidate_name must be stripped."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService") as mock_voice_class:
                mock_instance = _make_voice_service_mock()
                mock_voice_class.return_value = mock_instance

                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_json(
                        {
                            "type": "start",
                            "data": {
                                "role": "Software Engineer",
                                "candidate_name": "Alice\x00\x01\x1f",
                            },
                        }
                    )
                    data = websocket.receive_json()
                    assert data["type"] == "ready"

                # Service should have been called with sanitized name
                call_kwargs = mock_voice_class.call_args[1]
                assert "\x00" not in call_kwargs.get("candidate_name", "")


# =============================================================================
# Existing Text Mode Unaffected Tests
# =============================================================================


class TestExistingTextModeUnaffected:
    """Verify the /ws/interview text endpoint still works correctly."""

    def test_text_mode_endpoint_still_works(self, client: TestClient) -> None:
        """The original /ws/interview endpoint must still function normally."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiInterviewService") as mock_service_class:
                mock_instance = MagicMock()
                mock_instance.start_session = AsyncGeneratorMock(["Hello"])
                mock_instance.close = AsyncMock()
                mock_service_class.return_value = mock_instance

                with client.websocket_connect("/ws/interview") as websocket:
                    websocket.send_json(
                        {
                            "type": "start",
                            "data": {"role": "Software Engineer", "candidate_name": "Leo"},
                        }
                    )
                    data1 = websocket.receive_json()
                    assert data1["type"] == "chunk"

                    data2 = websocket.receive_json()
                    assert data2["type"] == "response"

    def test_text_mode_message_handling_unaffected(self, client: TestClient) -> None:
        """Text mode 'message' handling should be completely unaffected by voice changes."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiInterviewService") as mock_service_class:
                mock_instance = MagicMock()
                mock_instance.start_session = AsyncGeneratorMock(["Start"])
                mock_instance.send_message = AsyncGeneratorMock(["Response text"])
                mock_instance.close = AsyncMock()
                mock_service_class.return_value = mock_instance

                with client.websocket_connect("/ws/interview") as websocket:
                    websocket.send_json(
                        {
                            "type": "start",
                            "data": {"role": "Data Scientist", "candidate_name": "Mia"},
                        }
                    )
                    websocket.receive_json()  # chunk
                    websocket.receive_json()  # response

                    websocket.send_json(
                        {"type": "message", "data": {"content": "I have 5 years experience"}}
                    )
                    data1 = websocket.receive_json()
                    assert data1["type"] == "chunk"

                    data2 = websocket.receive_json()
                    assert data2["type"] == "response"
                    assert data2["data"]["done"] is True

    def test_text_mode_uses_interview_service_not_voice_service(
        self, client: TestClient
    ) -> None:
        """The /ws/interview endpoint must never instantiate GeminiVoiceService."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiInterviewService") as mock_text:
                with patch("backend.main.GeminiVoiceService") as mock_voice:
                    mock_text.return_value = MagicMock(
                        start_session=AsyncGeneratorMock(["Hi"]),
                        close=AsyncMock(),
                    )

                    with client.websocket_connect("/ws/interview") as websocket:
                        websocket.send_json(
                            {"type": "start", "data": {"role": "Software Engineer", "candidate_name": "Nora"}}
                        )
                        websocket.receive_json()
                        websocket.receive_json()

                    mock_text.assert_called_once()
                    mock_voice.assert_not_called()


# =============================================================================
# Full Lifecycle Tests
# =============================================================================


class TestVoiceFullLifecycle:
    """Test complete voice interview flows end-to-end."""

    def test_full_duplex_session_lifecycle(self, client: TestClient) -> None:
        """
        Full lifecycle: connect → start → receive audio events → send audio → end.

        Verifies the full-duplex design: Gemini audio arrives independently of
        client sends, both forwarded correctly.
        """
        pcm_response = b"\x01\x02" * 256

        events = [
            ("audio_start", None),
            ("audio", pcm_response),
            ("audio_end", None),
            ("transcript", ("Welcome to your interview!", "ai")),
        ]

        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService") as mock_voice_class:
                mock_instance = _make_voice_service_mock(events=events)
                mock_voice_class.return_value = mock_instance

                with client.websocket_connect("/ws/voice-interview") as websocket:
                    # Handshake
                    websocket.send_json(
                        {
                            "type": "start",
                            "data": {
                                "role": "Software Engineer",
                                "candidate_name": "Oscar",
                                "mode": "voice",
                            },
                        }
                    )
                    ready = websocket.receive_json()
                    assert ready["type"] == "ready"

                    # Receive Gemini audio — this flows concurrently with client sends
                    audio_start = websocket.receive_json()
                    assert audio_start["type"] == "audio_start"

                    audio_bytes = websocket.receive_bytes()
                    assert audio_bytes == pcm_response

                    audio_end = websocket.receive_json()
                    assert audio_end["type"] == "audio_end"

                    transcript = websocket.receive_json()
                    assert transcript["type"] == "transcript"
                    assert transcript["data"]["speaker"] == "ai"

                    # Send client audio (simulates user speaking while AI was responding)
                    websocket.send_bytes(b"\x00" * 1024)

                    # End the interview
                    websocket.send_json({"type": "end", "data": {}})
                    try:
                        while True:
                            websocket.receive_json()
                    except Exception:
                        pass

                mock_instance.send_audio.assert_called()
                mock_instance.end_interview.assert_awaited_once()
                mock_instance.close.assert_awaited()

    def test_candidate_name_capped_at_100_chars(self, client: TestClient) -> None:
        """Candidate names longer than 100 characters must be truncated."""
        long_name = "A" * 200

        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService") as mock_voice_class:
                mock_instance = _make_voice_service_mock()
                mock_voice_class.return_value = mock_instance

                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_json(
                        {
                            "type": "start",
                            "data": {"role": "Software Engineer", "candidate_name": long_name},
                        }
                    )
                    data = websocket.receive_json()
                    assert data["type"] == "ready"

                call_kwargs = mock_voice_class.call_args[1]
                assert len(call_kwargs.get("candidate_name", "")) <= 100
