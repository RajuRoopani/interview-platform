"""
AI Interview Platform — FastAPI Application
============================================
Routes
------
  GET  /                       Serve the frontend SPA (static/index.html)
  GET  /api/health             Health check endpoint
  GET  /api/config/roles       Return the list of available interview roles
  WS   /ws/interview           Real-time text interview session via WebSocket
  WS   /ws/voice-interview     Real-time full-duplex voice interview via WebSocket

WebSocket message protocol — text mode (/ws/interview)
-------------------------------------------------------
Client → Server  (JSON)
  {"type": "start",   "data": {"role": "<role>", "candidate_name": "<name>"}}
  {"type": "message", "data": {"content": "<user utterance>"}}
  {"type": "end",     "data": {}}

Server → Client  (JSON)
  {"type": "chunk",    "data": {"content": "<partial text>", "done": false}}
  {"type": "response", "data": {"content": "<full text>",    "done": true}}
  {"type": "error",    "data": {"content": "<error message>"}}

WebSocket message protocol — voice mode (/ws/voice-interview)
--------------------------------------------------------------
Full-duplex: both directions flow simultaneously without turn-taking.

Client → Server  (JSON text frames — control plane)
  {"type": "start", "data": {"role": "...", "candidate_name": "..."}}
  {"type": "end",   "data": {}}

Client → Server  (binary frames — audio data plane)
  Raw PCM audio: 16-bit signed, 16 kHz, mono
  Maximum frame size: 256 KB

Server → Client  (JSON text frames — control plane)
  {"type": "audio_start",  "data": {}}        — AI started speaking
  {"type": "audio_end",    "data": {}}        — AI finished speaking
  {"type": "transcript",   "data": {"content": "...", "speaker": "ai"|"user"}}
  {"type": "error",        "data": {"content": "..."}}

Server → Client  (binary frames — audio data plane)
  Raw PCM audio: 16-bit signed, 24 kHz, mono
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from backend.gemini_service import GeminiInterviewService, GeminiVoiceService

# ---------------------------------------------------------------------------
# Bootstrap
# ---------------------------------------------------------------------------

load_dotenv()  # Load .env if present — harmless when vars already in environment

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

if not os.getenv("GEMINI_API_KEY", "").strip():
    logger.warning(
        "⚠️  GEMINI_API_KEY is not set. "
        "The app will start, but interview sessions will not work until "
        "the key is supplied via the GEMINI_API_KEY environment variable."
    )

# ---------------------------------------------------------------------------
# Application factory
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent.parent  # /workspace/interview_platform/
STATIC_DIR = BASE_DIR / "static"

app = FastAPI(
    title="AI Interview Platform",
    description="Practice job interviews with a real-time AI interviewer powered by Gemini.",
    version="2.0.0",
)

# Mount static assets (CSS, JS, images).  The directory must exist for the
# mount to succeed — create it lazily so the app starts even before the
# UX engineer delivers assets.
STATIC_DIR.mkdir(parents=True, exist_ok=True)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# ---------------------------------------------------------------------------
# Available interview roles
# ---------------------------------------------------------------------------

INTERVIEW_ROLES: list[str] = [
    "Software Engineer",
    "Data Scientist",
    "Product Manager",
    "System Design",
]

# ---------------------------------------------------------------------------
# Constants — exported so tests can reference them directly
# ---------------------------------------------------------------------------

# Maximum allowed length for a single candidate message.
# Aligned with the frontend HTML maxlength attribute.
MAX_MESSAGE_LENGTH: int = 2000

# Maximum binary audio frame size (256 KB).
# Prevents memory exhaustion from oversized frames.
MAX_AUDIO_CHUNK_BYTES: int = 256 * 1024  # 256 KB

# Minimal fallback HTML returned when index.html has not been deployed yet.
_FALLBACK_HTML: str = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>AI Interview Platform</title>
</head>
<body>
  <h1>AI Interview Platform</h1>
  <p>The frontend assets are not yet available.  Backend is running.</p>
  <p>Visit <a href="/docs">/docs</a> for the API documentation.</p>
</body>
</html>"""

# ---------------------------------------------------------------------------
# HTTP routes
# ---------------------------------------------------------------------------


@app.get("/", include_in_schema=False, response_model=None)
async def serve_index():  # type: ignore[return]
    """Serve the single-page application entry point.

    Falls back to a minimal inline HTML page when index.html has not been
    deployed, so the backend can be tested independently without causing a
    500 error.
    """
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        # Return a safe inline fallback — never attempt FileResponse on a
        # path that does not exist, as that raises a FileNotFoundError.
        return HTMLResponse(content=_FALLBACK_HTML, status_code=200)
    return FileResponse(path=str(index_path), media_type="text/html")


@app.get("/api/health", include_in_schema=True)
async def health_check() -> JSONResponse:
    """Simple health check endpoint.

    Returns ``{"status": "ok"}`` with HTTP 200.  Used by the frontend,
    load-balancers, and tests to verify the server is reachable.
    """
    return JSONResponse(content={"status": "ok"})


@app.get("/api/config/roles", response_model=list[str])
async def get_roles() -> list[str]:
    """Return the list of available interview roles."""
    return INTERVIEW_ROLES


# ---------------------------------------------------------------------------
# WebSocket helper utilities
# ---------------------------------------------------------------------------


async def _send_json(ws: WebSocket, payload: dict[str, Any]) -> None:
    """Serialize *payload* to JSON and send it over *ws*."""
    await ws.send_text(json.dumps(payload))


async def _send_error(ws: WebSocket, message: str) -> None:
    """Send a structured error message to the client."""
    await _send_json(ws, {"type": "error", "data": {"content": message}})


async def _stream_to_ws(
    ws: WebSocket,
    generator,  # AsyncGenerator[str, None]
) -> str:
    """
    Drive an async generator that yields text chunks, forwarding each chunk
    to the WebSocket client as it arrives.

    Returns the concatenated full response text so the caller can send the
    final `response` frame.
    """
    accumulated: list[str] = []

    async for chunk in generator:
        if chunk:
            accumulated.append(chunk)
            await _send_json(
                ws,
                {
                    "type": "chunk",
                    "data": {"content": chunk, "done": False},
                },
            )

    full_response = "".join(accumulated)
    await _send_json(
        ws,
        {
            "type": "response",
            "data": {"content": full_response, "done": True},
        },
    )
    return full_response


# ---------------------------------------------------------------------------
# Text WebSocket endpoint (unchanged)
# ---------------------------------------------------------------------------


@app.websocket("/ws/interview")
async def interview_ws(websocket: WebSocket) -> None:
    """
    Real-time text interview session endpoint.

    Lifecycle
    ---------
    1. Accept connection (reject if API key is missing).
    2. Wait for a `start` message — instantiate ``GeminiInterviewService``
       and stream the opening greeting.
    3. Process `message` messages — stream AI responses.
    4. On `end` message — stream feedback, then close cleanly.
    5. Handle disconnections and errors gracefully throughout.
    """
    await websocket.accept()
    logger.info("WebSocket connection accepted from %s", websocket.client)

    # Guard: reject immediately if the API key is absent
    if not os.getenv("GEMINI_API_KEY", "").strip():
        await _send_error(
            websocket,
            "GEMINI_API_KEY is not configured on the server. "
            "Please contact the administrator.",
        )
        await websocket.close(code=1011)
        return

    interview_service: GeminiInterviewService | None = None

    try:
        while True:
            raw = await websocket.receive_text()

            # ----------------------------------------------------------------
            # Parse incoming message
            # ----------------------------------------------------------------
            try:
                msg = json.loads(raw)
                msg_type: str = msg.get("type", "")
                msg_data: dict[str, Any] = msg.get("data", {})
            except (json.JSONDecodeError, AttributeError):
                await _send_error(websocket, "Invalid JSON message format.")
                continue

            # ----------------------------------------------------------------
            # Handle: start
            # ----------------------------------------------------------------
            if msg_type == "start":
                role: str = str(msg_data.get("role", "Software Engineer"))
                # Sanitize candidate_name: strip non-printable/control
                # characters and cap at 100 chars to prevent prompt-injection
                # payloads from escaping the Gemini system prompt context.
                raw_name: str = str(msg_data.get("candidate_name", "Candidate"))
                candidate_name: str = (
                    "".join(ch for ch in raw_name if ch.isprintable()).strip()[:100]
                    or "Candidate"
                )

                if role not in INTERVIEW_ROLES:
                    await _send_error(
                        websocket,
                        f"Unknown role '{role}'. "
                        f"Valid roles are: {', '.join(INTERVIEW_ROLES)}.",
                    )
                    continue

                # Clean up any existing session
                if interview_service is not None:
                    await interview_service.close()

                interview_service = GeminiInterviewService(
                    role=role,
                    candidate_name=candidate_name,
                )
                logger.info(
                    "Interview started: role=%s candidate=%s",
                    role,
                    candidate_name,
                )

                try:
                    await _stream_to_ws(websocket, interview_service.start_session())
                except RuntimeError as exc:
                    await _send_error(websocket, str(exc))
                except Exception as exc:
                    logger.exception("Error during session start: %s", exc)
                    await _send_error(
                        websocket,
                        _classify_gemini_error(exc),
                    )

            # ----------------------------------------------------------------
            # Handle: message
            # ----------------------------------------------------------------
            elif msg_type == "message":
                if interview_service is None:
                    await _send_error(
                        websocket,
                        "No active interview session. Please send a 'start' message first.",
                    )
                    continue

                user_content: str = msg_data.get("content", "").strip()
                if not user_content:
                    await _send_error(websocket, "Message content cannot be empty.")
                    continue

                # Enforce server-side length cap (HTML maxlength is client-only
                # and trivially bypassed via a raw WebSocket client).
                if len(user_content) > MAX_MESSAGE_LENGTH:
                    await _send_error(
                        websocket,
                        f"Message too long. Maximum length is {MAX_MESSAGE_LENGTH} characters.",
                    )
                    continue

                try:
                    await _stream_to_ws(
                        websocket, interview_service.send_message(user_content)
                    )
                except RuntimeError as exc:
                    await _send_error(websocket, str(exc))
                except Exception as exc:
                    logger.exception("Error during message handling: %s", exc)
                    await _send_error(websocket, _classify_gemini_error(exc))

            # ----------------------------------------------------------------
            # Handle: end
            # ----------------------------------------------------------------
            elif msg_type == "end":
                if interview_service is None:
                    await _send_error(
                        websocket,
                        "No active interview session to end.",
                    )
                    continue

                try:
                    await _stream_to_ws(
                        websocket, interview_service.end_session()
                    )
                except RuntimeError as exc:
                    await _send_error(websocket, str(exc))
                except Exception as exc:
                    logger.exception("Error during session end: %s", exc)
                    await _send_error(websocket, _classify_gemini_error(exc))
                finally:
                    await interview_service.close()
                    interview_service = None

                # Signal graceful close to the client
                await websocket.close(code=1000)
                return

            # ----------------------------------------------------------------
            # Unknown message type
            # ----------------------------------------------------------------
            else:
                await _send_error(
                    websocket,
                    f"Unknown message type '{msg_type}'. "
                    "Expected one of: start, message, end.",
                )

    except WebSocketDisconnect:
        logger.info(
            "WebSocket client disconnected from %s", websocket.client
        )
    except Exception as exc:
        logger.exception("Unexpected WebSocket error: %s", exc)
        try:
            await _send_error(websocket, "An unexpected server error occurred.")
        except Exception:
            pass  # Connection may already be dead
    finally:
        if interview_service is not None:
            await interview_service.close()
            logger.debug("Interview service cleaned up on disconnect.")


# ---------------------------------------------------------------------------
# Voice WebSocket endpoint (full-duplex audio)
# ---------------------------------------------------------------------------


@app.websocket("/ws/voice-interview")
async def voice_interview_ws(websocket: WebSocket) -> None:
    """
    Real-time full-duplex voice interview session endpoint.

    Uses the Gemini Live API for true bidirectional audio streaming.

    Protocol
    --------
    Control plane (JSON text frames):
      - Client sends ``{"type": "start", "data": {"role": "...", "candidate_name": "..."}}``
        to begin; server opens Gemini Live session and sends back greeting.
      - Client sends ``{"type": "end", "data": {}}`` to trigger feedback and close.

    Audio data plane (binary frames):
      - Client sends raw PCM 16-bit 16 kHz mono chunks (microphone audio).
      - Server sends raw PCM 16-bit 24 kHz mono chunks (Gemini voice response).

    Lifecycle
    ---------
    1. Accept connection; reject if API key is absent.
    2. Wait for `start` JSON frame — create and connect GeminiVoiceService.
    3. Spawn background receive loop via `start_interview()` with callbacks.
    4. Receive frames in a loop:
       - Binary  → forward to Gemini as audio input.
       - Text    → handle `end` control message.
    5. On `end` — request feedback, wait for receive loop to drain, close cleanly.
    6. Handle disconnections and errors throughout.
    """
    await websocket.accept()
    logger.info("Voice WebSocket connection accepted from %s", websocket.client)

    # Guard: reject immediately if the API key is absent
    if not os.getenv("GEMINI_API_KEY", "").strip():
        await _send_error(
            websocket,
            "GEMINI_API_KEY is not configured on the server. "
            "Please contact the administrator.",
        )
        await websocket.close(code=1011)
        return

    voice_service: GeminiVoiceService | None = None

    # ------------------------------------------------------------------
    # Callback helpers — close over `websocket`
    # ------------------------------------------------------------------

    async def _on_audio(pcm_bytes: bytes) -> None:
        """Forward Gemini audio chunk to the browser as a binary frame."""
        try:
            await websocket.send_bytes(pcm_bytes)
        except Exception as exc:
            logger.warning("Failed to send audio frame to client: %s", exc)

    async def _on_transcript(text: str, speaker: str) -> None:
        """Forward a transcript event to the client as a JSON text frame."""
        try:
            await _send_json(
                websocket,
                {"type": "transcript", "data": {"content": text, "speaker": speaker}},
            )
        except Exception as exc:
            logger.warning("Failed to send transcript to client: %s", exc)

    async def _on_audio_start() -> None:
        """Notify the client that the AI has started speaking."""
        try:
            await _send_json(websocket, {"type": "audio_start", "data": {}})
        except Exception as exc:
            logger.warning("Failed to send audio_start to client: %s", exc)

    async def _on_audio_end() -> None:
        """Notify the client that the AI has finished speaking."""
        try:
            await _send_json(websocket, {"type": "audio_end", "data": {}})
        except Exception as exc:
            logger.warning("Failed to send audio_end to client: %s", exc)

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    try:
        while True:
            # receive() returns either text or bytes depending on frame type
            frame = await websocket.receive()

            # ---- Binary frame: audio data --------------------------------
            if "bytes" in frame and frame["bytes"] is not None:
                if voice_service is None:
                    # Client is sending audio before 'start' — ignore silently
                    # (could also send an error, but pre-start audio bursts are
                    # common while the UI is initialising microphone access)
                    continue

                # Enforce frame size limit
                audio_bytes = frame["bytes"]
                if len(audio_bytes) > MAX_AUDIO_CHUNK_BYTES:
                    await _send_error(
                        websocket,
                        f"Audio chunk too large. Maximum size is {MAX_AUDIO_CHUNK_BYTES} bytes.",
                    )
                    continue

                try:
                    await voice_service.send_audio(audio_bytes)
                except RuntimeError as exc:
                    await _send_error(websocket, str(exc))
                except Exception as exc:
                    logger.exception("Error forwarding audio to Gemini: %s", exc)
                    await _send_error(websocket, _classify_gemini_error(exc))

            # ---- Text frame: control message ----------------------------
            elif "text" in frame and frame["text"] is not None:
                raw_text: str = frame["text"]

                try:
                    msg = json.loads(raw_text)
                    msg_type: str = msg.get("type", "")
                    msg_data: dict[str, Any] = msg.get("data", {})
                except (json.JSONDecodeError, AttributeError):
                    await _send_error(websocket, "Invalid JSON message format.")
                    continue

                # ---- start ----------------------------------------------
                if msg_type == "start":
                    role: str = str(msg_data.get("role", "Software Engineer"))
                    raw_name: str = str(msg_data.get("candidate_name", "Candidate"))
                    candidate_name: str = (
                        "".join(ch for ch in raw_name if ch.isprintable()).strip()[:100]
                        or "Candidate"
                    )

                    if role not in INTERVIEW_ROLES:
                        await _send_error(
                            websocket,
                            f"Unknown role '{role}'. "
                            f"Valid roles are: {', '.join(INTERVIEW_ROLES)}.",
                        )
                        continue

                    # Close any previous session
                    if voice_service is not None:
                        await voice_service.close()

                    voice_service = GeminiVoiceService(
                        role=role,
                        candidate_name=candidate_name,
                    )
                    logger.info(
                        "Voice interview starting: role=%s candidate=%s",
                        role,
                        candidate_name,
                    )

                    try:
                        await voice_service.connect()
                        await voice_service.start_interview(
                            on_audio=_on_audio,
                            on_transcript=_on_transcript,
                            on_audio_start=_on_audio_start,
                            on_audio_end=_on_audio_end,
                        )
                    except RuntimeError as exc:
                        await _send_error(websocket, str(exc))
                        await voice_service.close()
                        voice_service = None
                    except Exception as exc:
                        logger.exception("Error starting voice session: %s", exc)
                        await _send_error(websocket, _classify_gemini_error(exc))
                        await voice_service.close()
                        voice_service = None

                # ---- end ------------------------------------------------
                elif msg_type == "end":
                    if voice_service is None:
                        await _send_error(
                            websocket,
                            "No active voice interview session to end.",
                        )
                        continue

                    try:
                        await voice_service.end_interview()
                        # Give the receive loop a moment to drain remaining audio
                        # before closing — up to 5 seconds.
                        receive_task = getattr(
                            voice_service, "_receive_task", None
                        )
                        if receive_task is not None and not receive_task.done():
                            try:
                                await asyncio.wait_for(
                                    asyncio.shield(receive_task), timeout=5.0
                                )
                            except (asyncio.TimeoutError, Exception):
                                pass  # Close anyway
                    except Exception as exc:
                        logger.exception("Error ending voice session: %s", exc)
                        await _send_error(websocket, _classify_gemini_error(exc))
                    finally:
                        await voice_service.close()
                        voice_service = None

                    await websocket.close(code=1000)
                    return

                # ---- unknown --------------------------------------------
                else:
                    await _send_error(
                        websocket,
                        f"Unknown message type '{msg_type}'. "
                        "Expected one of: start, end.",
                    )

            # ---- Disconnect signal (frame with neither bytes nor text) --
            else:
                # WebSocket disconnect frame — break out of the loop.
                break

    except WebSocketDisconnect:
        logger.info("Voice WebSocket client disconnected from %s", websocket.client)
    except Exception as exc:
        logger.exception("Unexpected voice WebSocket error: %s", exc)
        try:
            await _send_error(websocket, "An unexpected server error occurred.")
        except Exception:
            pass
    finally:
        if voice_service is not None:
            await voice_service.close()
            logger.debug("Voice interview service cleaned up on disconnect.")


# ---------------------------------------------------------------------------
# Gemini error classification
# ---------------------------------------------------------------------------


def _classify_gemini_error(exc: Exception) -> str:
    """
    Map common Gemini / networking exceptions to user-friendly messages.

    Handles standard HTTP status codes and common Google API error keywords
    including authentication, permission denied, quota, rate-limiting,
    timeout, and model-not-found patterns.
    """
    error_str = str(exc).lower()

    if (
        "api_key" in error_str
        or "api key" in error_str
        or "401" in error_str
        or "permission" in error_str
        or "denied" in error_str
    ):
        return (
            "Authentication failed. Please check that a valid GEMINI_API_KEY "
            "is configured on the server."
        )
    if "quota" in error_str or "rate" in error_str or "429" in error_str:
        return (
            "The AI service is temporarily rate-limited. "
            "Please wait a few seconds and try again."
        )
    if "timeout" in error_str or "deadline" in error_str:
        return "The request to the AI service timed out. Please try again."
    if "not found" in error_str or "404" in error_str:
        return "The requested AI model was not found. Please contact the administrator."

    return (
        "An error occurred while communicating with the AI service. "
        "Please try again."
    )


# ---------------------------------------------------------------------------
# Entry point (development)
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "backend.main:app",
        host="0.0.0.0",
        port=8000,
        reload=True,
        log_level="info",
    )
