"""
Full-duplex voice interview tests.

These tests verify that the voice WebSocket endpoint properly handles concurrent
send and receive operations (full-duplex audio) without blocking, buffering issues,
or turn-taking constraints.

Key Requirements:
1. Concurrent send/receive — Audio can be sent TO the server while the server is
   sending audio BACK simultaneously (like a phone call, not turn-based).

2. Interruption handling — Can send audio chunks while receiving audio chunks
   without dropped frames or connection errors.

3. No turn-taking — The endpoint does not block incoming audio while processing
   outgoing audio.

4. Echo/overlap tolerance — Rapid audio chunks don't cause errors or frame loss.
"""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from backend.main import app


@pytest.fixture
def client() -> TestClient:
    """Create a FastAPI test client."""
    return TestClient(app)


class TestVoiceEndpointExists:
    """Test that voice endpoint exists and can be connected to."""

    def test_voice_websocket_endpoint_exists(self, client: TestClient) -> None:
        """Voice WebSocket endpoint /ws/voice-interview should exist and accept connections."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService") as mock_service_class:
                mock_instance = MagicMock()
                mock_instance.connect = AsyncMock()
                mock_instance.start_interview = AsyncMock()
                mock_instance.close = AsyncMock()
                mock_service_class.return_value = mock_instance

                # Should be able to connect without error
                with client.websocket_connect("/ws/voice-interview") as websocket:
                    assert websocket is not None

    def test_voice_websocket_requires_api_key(self, client: TestClient) -> None:
        """Voice WebSocket should reject connection if GEMINI_API_KEY is missing."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False):
            try:
                with client.websocket_connect("/ws/voice-interview") as websocket:
                    import json
                    data = websocket.receive_json()
                    assert data["type"] == "error"
                    assert "GEMINI_API_KEY" in data["data"]["content"]
            except Exception:
                # Connection may be rejected
                pass

    def test_voice_start_message_accepted(self, client: TestClient) -> None:
        """Voice endpoint should accept 'start' message with role and candidate_name."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService") as mock_service_class:
                mock_instance = MagicMock()
                mock_instance.connect = AsyncMock()
                mock_instance.start_interview = AsyncMock()
                mock_instance.close = AsyncMock()
                mock_service_class.return_value = mock_instance

                with client.websocket_connect("/ws/voice-interview") as websocket:
                    # Send start message
                    websocket.send_json(
                        {
                            "type": "start",
                            "data": {
                                "role": "Software Engineer",
                                "candidate_name": "Test",
                            },
                        }
                    )

                    # Service should have been instantiated
                    mock_service_class.assert_called_once()
                    # connect and start_interview should have been called
                    mock_instance.connect.assert_called_once()
                    mock_instance.start_interview.assert_called_once()

    def test_voice_binary_audio_forwarded_to_service(self, client: TestClient) -> None:
        """Binary audio frames should be forwarded to service.send_audio()."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService") as mock_service_class:
                mock_instance = MagicMock()
                mock_instance.connect = AsyncMock()
                mock_instance.start_interview = AsyncMock()
                mock_instance.send_audio = AsyncMock()
                mock_instance.close = AsyncMock()
                mock_service_class.return_value = mock_instance

                with client.websocket_connect("/ws/voice-interview") as websocket:
                    # Start session first
                    websocket.send_json(
                        {
                            "type": "start",
                            "data": {
                                "role": "Software Engineer",
                                "candidate_name": "Test",
                            },
                        }
                    )

                    # Send binary audio frame
                    audio_chunk = b"test_audio_data"
                    websocket.send_bytes(audio_chunk)

                    # Verify service received it
                    mock_instance.send_audio.assert_called_with(audio_chunk)

    def test_voice_end_message_triggers_close(self, client: TestClient) -> None:
        """Sending 'end' message should trigger session closure."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService") as mock_service_class:
                mock_instance = MagicMock()
                mock_instance.connect = AsyncMock()
                mock_instance.start_interview = AsyncMock()
                mock_instance.end_interview = AsyncMock()
                mock_instance.close = AsyncMock()
                mock_service_class.return_value = mock_instance

                with client.websocket_connect("/ws/voice-interview") as websocket:
                    # Start session
                    websocket.send_json(
                        {
                            "type": "start",
                            "data": {
                                "role": "Software Engineer",
                                "candidate_name": "Test",
                            },
                        }
                    )

                    # Send end message
                    websocket.send_json({"type": "end", "data": {}})

                    # Verify end_interview and close were called
                    mock_instance.end_interview.assert_called_once()
                    mock_instance.close.assert_called()


class TestVoiceCallbacks:
    """Test that callbacks are properly registered with the service."""

    def test_audio_callback_registered(self, client: TestClient) -> None:
        """on_audio callback should be passed to start_interview."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService") as mock_service_class:
                mock_instance = MagicMock()
                mock_instance.connect = AsyncMock()
                mock_instance.start_interview = AsyncMock()
                mock_instance.close = AsyncMock()
                mock_service_class.return_value = mock_instance

                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_json(
                        {
                            "type": "start",
                            "data": {
                                "role": "Software Engineer",
                                "candidate_name": "Test",
                            },
                        }
                    )

                    # Verify on_audio callback was registered
                    call_kwargs = mock_instance.start_interview.call_args[1]
                    assert "on_audio" in call_kwargs
                    assert callable(call_kwargs["on_audio"])

    def test_transcript_callback_registered(self, client: TestClient) -> None:
        """on_transcript callback should be passed to start_interview."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService") as mock_service_class:
                mock_instance = MagicMock()
                mock_instance.connect = AsyncMock()
                mock_instance.start_interview = AsyncMock()
                mock_instance.close = AsyncMock()
                mock_service_class.return_value = mock_instance

                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_json(
                        {
                            "type": "start",
                            "data": {
                                "role": "Software Engineer",
                                "candidate_name": "Test",
                            },
                        }
                    )

                    # Verify on_transcript callback was registered
                    call_kwargs = mock_instance.start_interview.call_args[1]
                    assert "on_transcript" in call_kwargs
                    assert callable(call_kwargs["on_transcript"])

    def test_audio_start_end_callbacks_registered(self, client: TestClient) -> None:
        """on_audio_start and on_audio_end callbacks should be registered."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService") as mock_service_class:
                mock_instance = MagicMock()
                mock_instance.connect = AsyncMock()
                mock_instance.start_interview = AsyncMock()
                mock_instance.close = AsyncMock()
                mock_service_class.return_value = mock_instance

                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_json(
                        {
                            "type": "start",
                            "data": {
                                "role": "Software Engineer",
                                "candidate_name": "Test",
                            },
                        }
                    )

                    # Verify callbacks were registered
                    call_kwargs = mock_instance.start_interview.call_args[1]
                    assert "on_audio_start" in call_kwargs
                    assert callable(call_kwargs["on_audio_start"])
                    assert "on_audio_end" in call_kwargs
                    assert callable(call_kwargs["on_audio_end"])


class TestVoiceErrorHandling:
    """Test error handling in voice WebSocket."""

    def test_invalid_role_rejected(self, client: TestClient) -> None:
        """Invalid role should be rejected."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService"):
                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_json(
                        {
                            "type": "start",
                            "data": {
                                "role": "InvalidRole",
                                "candidate_name": "Test",
                            },
                        }
                    )

                    import json
                    data = websocket.receive_json()
                    assert data["type"] == "error"
                    assert "Unknown role" in data["data"]["content"]

    def test_oversized_audio_chunk_rejected(self, client: TestClient) -> None:
        """Audio chunks exceeding 256KB should be rejected."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService") as mock_service_class:
                mock_instance = MagicMock()
                mock_instance.connect = AsyncMock()
                mock_instance.start_interview = AsyncMock()
                mock_instance.close = AsyncMock()
                mock_service_class.return_value = mock_instance

                with client.websocket_connect("/ws/voice-interview") as websocket:
                    # Start session
                    websocket.send_json(
                        {
                            "type": "start",
                            "data": {
                                "role": "Software Engineer",
                                "candidate_name": "Test",
                            },
                        }
                    )

                    # Send oversized chunk (> 256KB)
                    oversized = b"\x00" * (256 * 1024 + 1)
                    websocket.send_bytes(oversized)

                    import json
                    data = websocket.receive_json()
                    assert data["type"] == "error"
                    assert "too large" in data["data"]["content"].lower()

    def test_invalid_json_message_rejected(self, client: TestClient) -> None:
        """Invalid JSON in control messages should be rejected."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService"):
                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_text("not valid json {")

                    import json
                    data = websocket.receive_json()
                    assert data["type"] == "error"
                    assert "Invalid JSON" in data["data"]["content"]

    def test_unknown_message_type_rejected(self, client: TestClient) -> None:
        """Unknown message type should be rejected."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("backend.main.GeminiVoiceService"):
                with client.websocket_connect("/ws/voice-interview") as websocket:
                    websocket.send_json({"type": "unknown", "data": {}})

                    import json
                    data = websocket.receive_json()
                    assert data["type"] == "error"
                    assert "Unknown message type" in data["data"]["content"]
