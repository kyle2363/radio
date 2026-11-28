"""FastAPI entry point for the Radio backend."""

# Disable ChromaDB telemetry before any chromadb imports
import os
os.environ["CHROMA_NO_ANALYTICS"] = "1"
os.environ["CHROMA_TELEMETRY_OFF"] = "1"

# Patch posthog.capture BEFORE importing chromadb - this is the actual source of the error
try:
    import posthog
    posthog.capture = lambda *a, **k: None
    posthog.disabled = True
except ImportError:
    pass

import asyncio
import json
import logging
import math
import re
import sys
import threading
import tempfile
import time
from datetime import datetime
from typing import List, Literal, Optional
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Form, Query, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager
import uvicorn

import chromadb
import config
from server_settings import load_server_settings
from websocket_delivery import ClientDelivery
from api_security import ApiSecurity

from db import database
from db.chroma import get_chroma_client
from ingest import pipeline
from mobile_catalog import IngestActivity
_catalog_ingest_activity = IngestActivity()
from engine.desktop_playback import DesktopPlayback, LazyNativeOutput
from engine import queue as queue_engine
from engine import mood as mood_engine
from engine import archetype as archetype_engine
from engine import energy as energy_engine
from engine.process_manager import get_process_manager

logging.basicConfig(level=logging.INFO)
# httpx logs every request at INFO (e.g. llama.cpp /v1/models health polls); keep warnings only.
logging.getLogger("httpx").setLevel(logging.WARNING)
from access_logging import configure_access_logging
configure_access_logging()
logging.getLogger("torio._extension.utils").setLevel(logging.ERROR)
logger = logging.getLogger(__name__)
_playback_logger = logging.getLogger(__name__ + ".playback")
_server_ready = False
_server_settings = load_server_settings()


def _clear_stale_session_filters():
    """Genre/artist filters are session-only; a persisted value (for example
    from a settings import) must not silently narrow every later session."""
    for key in ("genre_filter", "artist_filter"):
        if database.get_setting(key):
            database.set_setting(key, "")


@asynccontextmanager
async def lifespan(app):
    startup_stop = threading.Event()
    app.state._startup_stop = startup_stop
    app.state._startup_threads = []

    def start_auxiliary(target, name):
        worker = threading.Thread(target=target, daemon=True, name=name)
        app.state._startup_threads.append(worker)
        worker.start()

    database.init_db()
    database.close_stale_sessions()
    database.cleanup_old_mood_repulsion(days=30)
    _clear_stale_session_filters()
    # Seed recommendation_filters if not present
    if not database.get_setting("recommendation_filters"):
        database.set_setting("recommendation_filters", json.dumps({
            "folders": [],
            "mtime_min_days": None,
            "mtime_max_days": None,
            "artist_mode": None,
            "artists": [],
        }))
    print(f"Database initialized at {config.DB_PATH}")
    print(f"Music directory: {config.MUSIC_DIR}")
    print(f"Acestep JSON directory: {config.ACESTEP_JSON_DIR}")

    # Process manager: auto-start external services (llama.cpp, etc.)
    # Skips already-running instances via health check.
    if config.PROC_MGR_ENABLED:
        pm = get_process_manager()
        started = pm.start_all_auto()
        for name, ok in started.items():
            display = pm.get(name).display_name if pm.get(name) else name
            if ok:
                print(f"  Process started: {display}")
            else:
                status = pm.get_status(name)
                if status["state"] == "running":
                    print(f"  Process already running: {display}")
                else:
                    print(f"  Process not started: {display} (not configured or failed)")

    # ChromaDB health check (async, non-blocking)
    def _run_chroma_health():
        try:
            _chromadb_health_check()
        except Exception as e:
            logger.debug("Startup ChromaDB health check failed: %s", e)
    start_auxiliary(_run_chroma_health, "chroma-startup-health")

    # Clear stale DJ effect cache files on startup
    from engine.dj_effects import cleanup_cache as cleanup_dj_cache
    cleanup_dj_cache(max_age_hours=24)

    # Clear stale audio separator output on startup
    try:
        from engine.audio_separator import cleanup as cleanup_separator
        cleanup_separator()
    except Exception as e:
        logger.warning("Audio separator cleanup failed: %s", e)

    # Clear stale TTS cache files on startup
    tts_cache_dir = config.TTS_CACHE_DIR
    if os.path.isdir(tts_cache_dir):
        removed = 0
        for fname in os.listdir(tts_cache_dir):
            fpath = os.path.join(tts_cache_dir, fname)
            if os.path.isfile(fpath):
                try:
                    os.remove(fpath)
                    removed += 1
                except Exception:
                    pass
        if removed > 0:
            logger.info("Cleared %d stale TTS cache files", removed)

    # Listening sessions warm their own queues when a controller connects.

    # Check TTS engine status (async, non-blocking)
    def _check_tts_voice():
        if startup_stop.wait(3) or not config.TTS_ENABLED:
            return
        try:
            from announcer.voice_manager import get_voice_manager
            vm = get_voice_manager()
            vm.set_database(database)
            vm.initialize()

            # Check OmniVoice availability
            omnivoice_ok = False
            try:
                from announcer.omnivoice_engine import OmniVoiceTTSEngine
                test = OmniVoiceTTSEngine()
                omnivoice_ok = test.is_ready()
                voices = test.get_available_voices()
                if omnivoice_ok:
                    print(f"TTS: OmniVoice ready (GPU available, {len(voices)} voice(s))")
                else:
                    print("TTS: OmniVoice GPU not available — will use Piper fallback")
            except ImportError:
                print("TTS: OmniVoice not installed — using Piper")
            except Exception as e:
                print(f"TTS: OmniVoice check failed: {e} — using Piper")

            # Check ZONOS3-Mini server (trial engine, only probed when selected)
            if (vm.get_status().get("active_engine") == "zonos3"):
                try:
                    if vm.get_engine("zonos3").is_ready():
                        print(f"TTS: ZONOS3 server ready at {config.ZONOS3_BASE_URL}")
                    else:
                        print(f"TTS: ZONOS3 server not reachable at {config.ZONOS3_BASE_URL} — will use Piper fallback")
                except Exception as e:
                    print(f"TTS: ZONOS3 check failed: {e}")

            # Check Piper fallback
            try:
                from announcer.tts_engine import PiperTTSEngine
                eng = vm.get_engine("piper")
                if isinstance(eng, PiperTTSEngine):
                    available = eng.get_available_voices()
                    if eng.voice_downloaded("amy"):
                        print(f"TTS: Piper voice 'amy' ready ({len(available)} voice(s) available)")
                    else:
                        print("TTS: Piper voice 'amy' not downloaded — attempting download...")
                        ok = eng.load_voice("amy")
                        if ok:
                            print("TTS: Piper voice 'amy' downloaded successfully")
                        else:
                            print("TTS: Piper voice download failed — will use tone fallback")
            except Exception as e:
                print(f"TTS: Piper check failed: {e}")

            # Show active engine
            status = vm.get_status()
            print(f"TTS: Active engine = {status['active_engine']}, voice = {status['active_voice'] or '(none)'}")

            # Warm OmniVoice in the background so the first announcement isn't the cold one that falls back to Piper.
            if (omnivoice_ok and status.get("active_engine") == "omnivoice" and not startup_stop.is_set()
                    and (database.get_setting("tts_enabled") or "true").lower() != "false"
                    and (database.get_setting("omnivoice_warm_up") or "true").lower() != "false"):
                started = time.time()
                warm = vm.get_engine("omnivoice").warm_up()
                print(f"TTS: OmniVoice warm-up {'done' if warm else 'failed'} in {time.time() - started:.0f}s")

        except Exception as e:
            print(f"TTS startup check: {e}")

    if config.TTS_ENABLED:
        start_auxiliary(_check_tts_voice, "tts-startup-probe")

    # Start broadcast worker for thread-safe WebSocket messaging
    global _legacy_delivery
    _legacy_delivery = ClientDelivery(on_disconnect=_remove_legacy_client)
    _set_broadcast_loop(asyncio.get_event_loop())
    app.state._broadcast_worker = asyncio.create_task(_broadcast_worker())
    logger.info("Broadcast worker started")

    global _server_ready
    _server_ready = True
    print("Server ready.")

    try:
        yield
    finally:
        _server_ready = False
        await _shutdown_runtime()


app = FastAPI(title="Radio", version="0.1.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(_server_settings.security.trusted_origins),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ============================================================
# Health Check
# ============================================================

@app.get("/api/health")
def health():
    """Health check / readiness probe endpoint."""
    import os as _os
    from fastapi.responses import JSONResponse
    db_ok = _os.path.exists(config.DB_PATH)
    status_code = 200 if _server_ready else 503
    return JSONResponse(
        status_code=status_code,
        content={
            "status": "ok" if _server_ready else "starting",
            "database": "connected" if db_ok else "missing",
            "version": "0.1.0",
        },
    )


def _chromadb_health_check():
    """Compare embedding identities with SQLite, including missing/stale entries."""
    from db.vector_health import check_vector_health
    return check_vector_health(database, get_chroma_client, config, logger)


@app.get("/api/chroma/health")
def chroma_health():
    """ChromaDB health check endpoint — returns collection stats and detects issues."""
    return _chromadb_health_check()


# WebSocket clients
_connected_clients_lock = threading.Lock()
connected_clients: list[WebSocket] = []


class MoodSetRequest(BaseModel):
    state: str


class VibeLockActivateRequest(BaseModel):
    song_id: int


class CommandRequest(BaseModel):
    text: str


class SeekRequest(BaseModel):
    ms: int = 0


class PlayModeRequest(BaseModel):
    mode: str


class VolumeRequest(BaseModel):
    volume: int = 70


class EqRequest(BaseModel):
    preset: str = "off"


class BlacklistRequest(BaseModel):
    level: str = "never_play"
    reason: str = "user"
    mood: str | None = None
    artist: str | None = None
    cluster_ids: list[int] | None = None


class CollectionCreateRequest(BaseModel):
    name: str
    description: str = ""


class CollectionUpdateRequest(BaseModel):
    name: str | None = None
    description: str | None = None


class CollectionAddSongRequest(BaseModel):
    song_id: int
    position: int | None = None


class CollectionReorderRequest(BaseModel):
    song_ids: list[int]


class CollectionSyncRequest(BaseModel):
    enabled: bool
    # Re-sharing after the phone changed the playlist: which copy to keep. None asks first.
    keep: Optional[Literal["desktop", "phone"]] = None


class TagsRequest(BaseModel):
    user_tags: list | None = None
    user_notes: str | None = None


class MetadataUpdateRequest(BaseModel):
    artist: str | None = None
    title: str | None = None
    album: str | None = None
    bpm: int | None = None
    duration_secs: float | None = None
    keyscale: str | None = None
    timesignature: str | None = None
    vocal_language: str | None = None
    lyrics: str | None = None
    caption: str | None = None


class DjEffectEligibleRequest(BaseModel):
    eligible: bool


class SongsByIdsRequest(BaseModel):
    song_ids: List[int]


class ReorderRequest(BaseModel):
    order: list[int | None]


class SkipFeedbackRequest(BaseModel):
    reason: str = "just_skip"
    duration: str | None = None  # "24h", "session", "permanent", or None


class SleepTimerRequest(BaseModel):
    minutes: int
    fade_seconds: int = 30
    switch_to_chill: bool = True


_broadcast_queue: asyncio.Queue = asyncio.Queue(maxsize=256)
_broadcast_loop = None


def _set_broadcast_loop(loop):
    """Called from the event loop thread to store the running loop reference."""
    global _broadcast_loop
    _broadcast_loop = loop


def _remove_legacy_client(websocket):
    with _connected_clients_lock:
        if websocket in connected_clients:
            connected_clients.remove(websocket)


_legacy_delivery = ClientDelivery(on_disconnect=_remove_legacy_client)


async def _broadcast_worker():
    """Fan out notifications into bounded independent client queues."""
    try:
        while True:
            _, _, message = await _broadcast_queue.get()
            try:
                _legacy_delivery.publish(message)
            finally:
                _broadcast_queue.task_done()
    finally:
        await _legacy_delivery.close()


async def _send_websocket_text(websocket: WebSocket, message: str):
    await _legacy_delivery.send_text(websocket, message)


async def _send_websocket_json(websocket: WebSocket, message: dict):
    await _legacy_delivery.send_json(websocket, message)


def _enqueue_broadcast(item):
    try:
        _broadcast_queue.put_nowait(item)
    except asyncio.QueueFull:
        # Notifications are reconciled by authoritative snapshots, never replayed.
        logger.warning("Legacy broadcast backlog full; notification dropped")


def broadcast(event_type: str, data: dict):
    """Scope new controllers while preserving desktop compatibility events."""
    binding = player_engine.scoped_binding()
    if binding is not None:
        _playback_hub.emit(binding.session_id, event_type, data)
        if _playback_sessions is None or _playback_sessions._vlc_session != binding.session_id:
            return
    _broadcast_legacy(event_type, data)


def _broadcast_legacy(event_type, data):
    message = {"event": event_type, **data}
    logger.debug(f"broadcast: event={event_type}, clients={len(connected_clients)}")
    loop = _broadcast_loop
    if loop and not loop.is_closed():
        try:
            loop.call_soon_threadsafe(_enqueue_broadcast, (event_type, data, message))
        except RuntimeError as e:
            if "closed" not in str(e).lower():
                logger.warning("Broadcast failed: %s", e)
    else:
        logger.debug("Broadcast: no running loop, skipping event=%s", event_type)


@app.websocket("/ws/events")
async def websocket_endpoint(websocket: WebSocket):
    """Real-time event stream for song_ended, queue_updated, mood_changed, etc."""
    await websocket.accept()
    _legacy_delivery.add(websocket)
    with _connected_clients_lock:
        connected_clients.append(websocket)
    logger.info(f"WebSocket client connected. Total clients: {len(connected_clients)}")
    try:
        while True:
            data = await websocket.receive_text()
            if data == "ping":
                await _send_websocket_text(websocket, "pong")
            elif data == "position_request":
                qm = _get_queue_manager()
                with qm._condition:
                    current_id = qm._current_song_id
                if current_id:
                    try:
                        song = database.get_song(current_id)
                        position = 0.0
                        elapsed_ms = 0
                        duration_ms = 0
                        if song:
                            duration_ms = int((song.get("duration_secs") or 0) * 1000)
                        p = _get_player()
                        if p and p.is_playing():
                            elapsed_ms = p.get_time()
                            position = p.get_position()
                        await _send_websocket_json(websocket, {
                            "event": "position_update",
                            "elapsed_ms": elapsed_ms,
                            "duration_ms": duration_ms,
                            "position": position,
                        })
                    except Exception:
                        pass
    except WebSocketDisconnect:
        with _connected_clients_lock:
            if websocket in connected_clients:
                connected_clients.remove(websocket)
        logger.info(f"WebSocket client disconnected. Total clients: {len(connected_clients)}")
    except Exception as e:
        logger.error(f"WebSocket error: {e}")
        with _connected_clients_lock:
            if websocket in connected_clients:
                connected_clients.remove(websocket)

    finally:
        _legacy_delivery.remove(websocket)
        _remove_legacy_client(websocket)


# Global engine instances
_queue_manager = None
_mood_state_machine = None
_singleton_lock = threading.RLock()
_playback_sessions = None
_native_player = None


def _get_playback_sessions():
    global _playback_sessions
    if _playback_sessions is None:
        with _singleton_lock:
            if _playback_sessions is None:
                from db.playback_store import PlaybackStore
                from playback_sessions import PlaybackSessions
                store = PlaybackStore()
                store.recover_interrupted()
                _playback_sessions = PlaybackSessions(store, _get_media_service,
                    emit=_emit_playback, vlc_output_factory=_native_output,
                    producer_online=lambda session_id, client_id: _playback_hub.is_connected(session_id, client_id))
    return _playback_sessions


def _native_output(session_id, owner, observer):
    def create():
        global _native_player
        from engine.player import get_player
        from engine.vlc_session_output import VlcSessionOutput
        _native_player = get_player()
        def resolve(item):
            media = _get_media_service()
            if item.get('resource_id'):
                return str(media.resolve_resource(item['resource_id']))
            song = database.get_song(item.get('track_id') or item.get('song_id'))
            if not song or not song.get('filepath'):
                raise FileNotFoundError('Media unavailable')
            # The streaming service applies the same canonical allowlist to VLC.
            return str(media.resolve_track(item.get('track_id') or item['song_id']))
        return VlcSessionOutput(_native_player, resolve, observer)
    return LazyNativeOutput(create)


def _emit_playback(session_id, event, data):
    _playback_hub.emit(session_id, event, data)
    # Legacy subscribers receive only the currently selected desktop session.
    if _playback_sessions is not None and _playback_sessions._vlc_session == session_id:
        owner = _playback_sessions._owners.get(session_id)
        if owner is not None:
            player_engine.remember(_playback_sessions, session_id, owner)
        _broadcast_legacy(event, data)


player_engine = DesktopPlayback(_get_playback_sessions,
    state_path_factory=lambda: os.path.join(config.DATA_DIR, 'desktop-controller.json'))


@app.middleware('http')
async def _desktop_request_scope(request, call_next):
    from fastapi.responses import JSONResponse
    from db.playback_store import ConflictError
    try:
        # The API security middleware is installed last, outside this boundary.
        sid = request.headers.get('X-Radio-Playback-Session')
        owner = request.headers.get('X-Radio-Playback-Owner')
        if sid is not None and (len(sid) > 128 or not owner or len(owner) > 256):
            return JSONResponse({'detail': 'Invalid playback controller'}, status_code=403)
        with player_engine.scope(session_id=sid, owner=owner):
            response = await call_next(request)
            binding = player_engine.scoped_binding()
            if binding is not None:
                await asyncio.to_thread(player_engine.remember, binding.service, binding.session_id, binding.owner)
            if binding is not None and request.method in ('POST', 'PUT', 'DELETE') and response.status_code < 400:
                await asyncio.to_thread(binding.service._persist, binding.session_id, binding.owner)
                await asyncio.to_thread(binding.service._publish, binding.session_id, 'playback_state', {})
            return response
    except PermissionError:
        return JSONResponse({'detail': 'Invalid playback controller'}, status_code=403)
    except KeyError:
        return JSONResponse({'detail': 'Playback session not found'}, status_code=404)
    except ConflictError:
        return JSONResponse({'detail': 'Playback session changed; refresh controls'}, status_code=409)

# RMS envelope cache for audio-reactive waveform
_rms_cache = {}  # {song_id: [float, ...]} — 100-bin normalized envelope
_current_rms_song_id = None
_rms_lock = threading.Lock()


def _get_current_audio_rms(position_pct: float) -> float:
    """Get interpolated RMS value for current playback position.

    Args:
        position_pct: 0.0 to 1.0 (current playback position as fraction)

    Returns RMS value (0.0-1.0) or 0.5 if no envelope available.
    """
    global _current_rms_song_id
    p = player_engine.get_player()
    song_id = p.get_current_song_id()
    if song_id is None:
        return 0.5
    with _rms_lock:
        if _current_rms_song_id != song_id:
            # Load envelope for new song
            song = database.get_song(song_id)
            if song and song.get("rms_envelope"):
                try:
                    _rms_cache[song_id] = json.loads(song["rms_envelope"])
                except (json.JSONDecodeError, TypeError):
                    _rms_cache[song_id] = None
            else:
                _rms_cache[song_id] = None
            _current_rms_song_id = song_id
        envelope = _rms_cache.get(song_id)
    if not envelope:
        return 0.5
    idx = min(int(position_pct * len(envelope)), len(envelope) - 1)
    return envelope[idx]


def _get_queue_manager():
    return player_engine.get_player().context.queue


def _get_mood_state_machine():
    return player_engine.get_player().context.mood


from engine.song_embeddings import fetch_song_embeddings as _fetch_song_embeddings


_sleep_timer = None

def _get_sleep_timer():
    from engine.desktop_playback import SessionSleepTimer
    return SessionSleepTimer(player_engine.get_player())


# ============================================================
# Ingest Endpoints
# ============================================================

@app.get("/api/ingest/status")
def ingest_status():
    return database.get_ingest_status()


@app.get("/api/ingest/summary")
def ingest_summary():
    total = database.get_total_song_count()
    status = database.get_ingest_status()
    return {"total_songs": total, "by_phase": status}


# ============================================================
# Recovery Score
# ============================================================

@app.post("/api/recovery/calculate")
def calculate_recovery():
    """Recalculate recovery_score for all songs."""
    song_ids = database.get_all_song_ids()
    count = 0
    for sid in song_ids:
        database.calculate_recovery_score(sid)
        count += 1
    return {"status": "done", "songs_updated": count}


@app.post("/api/songs/{song_id}/avg-completion")
def update_song_avg_completion(song_id: int, completion_pct: float = 100.0):
    """Update avg_completion for a song."""
    database.update_avg_completion(song_id, completion_pct)
    return {"status": "updated", "song_id": song_id}


@app.post("/api/ingest/scan")
def ingest_scan():
    from ingest import scanner
    result = scanner.scan_music_dir(config.MUSIC_DIR)
    return {
        "total_files": result["total_files"],
        "unique_files": result["unique_files"],
        "duplicates": result["duplicates"],
        "duplicate_details": result["duplicate_details"],
    }


@app.get("/api/ingest/progress")
def ingest_progress():
    """Return current ingest progress for UI polling."""
    return pipeline.get_ingest_progress()


@app.post("/api/ingest/run")
def ingest_run():
    """Start the ingest pipeline in a background thread."""
    def _run():
        try:
            pipeline.run_ingest()
        except Exception as e:
            logger.error("Ingest failed: %s", e)

    started = pipeline.start_job(lambda: _catalog_ingest_activity.track(_run)())
    if not started:
        progress = pipeline.get_ingest_progress()
        return {"status": "already_running", "phase": progress.get("phase")}
    return {"status": "started"}


# ──────────────────────────────────────────────────────────
# Step-by-step phase execution
# ──────────────────────────────────────────────────────────

PHASE_PREREQUISITES = {
    "understand": None,  # checks internally
    "raw": None,
    "analyze": lambda: database.get_by_ingest_phase("raw"),
    "normalize": lambda: [
        row["id"] for row in database.get_connection().execute(
            "SELECT id FROM songs WHERE raw_rms IS NOT NULL"
        ).fetchall()
    ],
    "describe": lambda: database.get_by_ingest_phase("analyzed"),
    "embed": lambda: database.get_by_ingest_phase("described"),
    "audio_embed": lambda: database.get_by_ingest_phase("embedded") + database.get_by_ingest_phase("clustered"),
    "cluster": lambda: database.get_by_ingest_phase("embedded") + database.get_by_ingest_phase("clustered"),
    "lyrics_timing": lambda: database.get_connection().execute(
        "SELECT id FROM songs WHERE lyrics IS NOT NULL AND lyrics != '' AND lyrics != 'lyrics not found' AND lyrics != 'TODO'"
    ).fetchall(),
}

PHASE_FUNCTIONS = {
    "understand": pipeline.run_phase_understand,
    "raw": pipeline.run_phase_raw,
    "analyze": pipeline.run_phase_analyze,
    "normalize": pipeline.run_phase_normalize,
    "describe": pipeline.run_phase_describe,
    "embed": pipeline.run_phase_embed,
    "audio_embed": pipeline.run_phase_embed_audio,
    "cluster": pipeline.run_phase_cluster,
    "lyrics_timing": pipeline.run_phase_lyrics_timing,
}


@app.post("/api/ingest/run-phase/{phase_name}")
def ingest_run_phase(phase_name: str):
    """Run a single ingest phase in a background thread."""
    if phase_name not in PHASE_FUNCTIONS:
        return {"error": f"Unknown phase: {phase_name}. Valid: {list(PHASE_FUNCTIONS.keys())}"}

    progress = pipeline.get_ingest_progress()
    if progress["running"]:
        return {"status": "already_running", "current_phase": progress["phase"]}

    # Check prerequisites — how many songs are ready?
    prereq = PHASE_PREREQUISITES.get(phase_name)
    ready_count = 0
    if prereq:
        result = prereq()
        ready_count = len(result) if result else 0

    if ready_count == 0 and phase_name not in ("raw", "understand"):
        return {"status": "no_work", "phase": phase_name, "ready": 0}

    if phase_name == "raw":
        # Raw always has work if music dir has files
        from ingest import scanner
        ready_count = len(scanner.find_audio_files(config.MUSIC_DIR))
    elif phase_name == "understand":
        # Understand checks internally for MP3s without acestep JSONs
        from ingest.pipeline import _find_unprocessed_mp3s
        unprocessed = _find_unprocessed_mp3s()
        ready_count = len(unprocessed)

    def _run():
        try:
            result = PHASE_FUNCTIONS[phase_name]()
            logger.info("Phase %s complete: %s", phase_name, result)
        except Exception as e:
            logger.error("Phase %s failed: %s", phase_name, e)

    started = pipeline.start_job(lambda: _catalog_ingest_activity.track(_run)())
    if not started:
        progress = pipeline.get_ingest_progress()
        return {"status": "already_running", "current_phase": progress.get("phase")}
    return {"status": "started", "phase": phase_name, "ready": ready_count}


@app.get("/api/ingest/phase-status")
def ingest_phase_status():
    """Return song counts per ingest phase for step-by-step UI."""
    status = database.get_ingest_status()
    total = database.get_total_song_count()
    return {"by_phase": status, "total": total}


@app.post("/api/ingest/reprocess/{song_id}")
@pipeline.exclusive_job
def ingest_reprocess(song_id: int):
    """Reset a single song to raw phase for re-processing."""
    song = database.get_song(song_id)
    if not song:
        return {"error": "Song not found"}
    database.set_ingest_phase(song_id, "raw")
    return {"status": "requeued", "song_id": song_id}


@app.get("/api/ingest/failures")
def ingest_failures():
    """Get songs that failed during ingest."""
    return database.get_ingest_failures()


@app.post("/api/ingest/retry-failures")
@pipeline.exclusive_job
def ingest_retry_failures():
    """Reset all failed songs to raw phase for re-processing."""
    failures = database.get_ingest_failures()
    count = 0
    for f in failures:
        phase = f.get("ingest_phase")
        if phase in ("raw", "analyzed", "described", "embedded"):
            # Keep the valid phase so the normal pipeline retries at the point
            # that failed; clear only the error marker.
            conn = database.get_connection()
            try:
                conn.execute("UPDATE songs SET ingest_error = '' WHERE id = ?", (f["id"],))
                conn.commit()
            finally:
                conn.close()
            count += 1
        elif phase == "clustered" or (phase and phase.endswith("failed")):
            database.set_ingest_phase(f["id"], "raw")
            conn = database.get_connection()
            try:
                conn.execute("UPDATE songs SET ingest_error = '' WHERE id = ?", (f["id"],))
                conn.commit()
            finally:
                conn.close()
            count += 1
    return {"status": "retried", "count": count}


@app.post("/api/embed/rebuild-audio")
@_catalog_ingest_activity.track
@pipeline.exclusive_job
def rebuild_audio_embeddings():
    """Rebuild MuQ-MuLan audio embeddings for all songs.

    One-time migration endpoint. Requires torch + muq packages.
    Runs synchronously — for 342 songs, expect ~3 min on GPU, ~30 min on CPU.
    """
    if not config.MUQ_ENABLED:
        return {"error": "MuQ is disabled (set MUQ_ENABLED=true)"}

    try:
        from llm.muq_engine import is_available
        if not is_available():
            return {"error": "MuQ-MuLan not available (install torch + muq)"}
    except Exception as e:
        return {"error": f"MuQ check failed: {e}"}

    from ingest import embedder
    from tqdm import tqdm

    # Get all songs that have been text-embedded or clustered
    embedded_songs = database.get_by_ingest_phase("embedded")
    clustered_songs = database.get_by_ingest_phase("clustered")
    all_songs = embedded_songs + clustered_songs
    song_ids = [s["id"] for s in all_songs]

    if not song_ids:
        return {"error": "No songs available for audio embedding"}

    print(f"Rebuilding audio embeddings for {len(song_ids)} songs...")
    with pipeline.model_stage(None):
        embedded_ids = embedder.embed_audio_songs(song_ids)
    print(f"Audio-embedded {len(embedded_ids)} songs")

    return {
        "status": "complete",
        "total": len(song_ids),
        "embedded": len(embedded_ids),
    }


@app.post("/api/ingest/reembed-all")
@_catalog_ingest_activity.track
@pipeline.exclusive_job
def reembed_all():
    """Re-embed all songs with updated embedding text (folder, collection, neighboring folder).

    Runs synchronously — for 700+ songs, expect ~5-10 min.
    Requires the embedding LLM server to be running.
    """
    from ingest import embedder

    # Get all songs that have been through the pipeline (embedded or clustered)
    embedded_songs = database.get_by_ingest_phase("embedded")
    clustered_songs = database.get_by_ingest_phase("clustered")
    all_songs = embedded_songs + clustered_songs
    song_ids = [s["id"] for s in all_songs]

    if not song_ids:
        return {"error": "No songs available for re-embedding"}

    progress = pipeline._ingest_progress
    pipeline._reset_progress()
    progress.update({"phase": "reembed", "running": True, "total": len(song_ids), "processed": 0, "current_song": ""})

    success = 0
    failed = 0
    try:
        with pipeline.model_stage("llama_embed"):
            for i, song_id in enumerate(song_ids):
                song = database.get_song(song_id)
                progress["processed"] = i + 1
                if not song:
                    failed += 1
                    continue
                progress["current_song"] = f"{song.get('artist', '?')} - {song.get('title', '?')}"
                if embedder.embed_song(song_id, song):
                    success += 1
                else:
                    failed += 1
    finally:
        progress["running"] = False

    # Invalidate constellation cache so it rebuilds with new embeddings
    qm = _get_queue_manager()
    if hasattr(qm, '_constellations') and qm._constellations:
        qm._constellations.invalidate()

    return {
        "status": "complete",
        "total": len(song_ids),
        "success": success,
        "failed": failed,
    }


@app.post("/api/ingest/reprocess-single/{song_id}")
@_catalog_ingest_activity.track
@pipeline.exclusive_job
def ingest_reprocess_single(song_id: int):
    """Re-analyze a single song's audio features and re-normalize the library."""
    song = database.get_song(song_id)
    if not song:
        return {"error": "Song not found"}
    if not song.get("filepath") or not os.path.exists(song["filepath"]):
        return {"error": "File not found"}

    from ingest import audio as audio_module

    # Re-analyze this one song
    result = audio_module.analyze_audio(song["filepath"])
    gain_db = audio_module.measure_loudness(song["filepath"])
    result["gain_db"] = gain_db
    database.update_song(song_id, **result)

    updates = audio_module.normalize_current_songs(database.get_all_raw_features())
    pipeline.apply_normalization_updates(updates)
    normalized = database.get_song(song_id)

    return {
        "status": "reprocessed",
        "song_id": song_id,
        "energy": normalized.get("energy") if normalized else result.get("energy"),
        "valence": normalized.get("valence") if normalized else result.get("valence"),
    }


# ============================================================
# Song Endpoints
# ============================================================

@app.get("/api/songs")
def list_songs(
    page: int = 1,
    page_size: int = 50,
    search: str = "",
    sort_by: str = "title",
    sort_dir: str = "asc",
    cluster_id: int | None = None,
    min_energy: float | None = None,
    max_energy: float | None = None,
    min_valence: float | None = None,
    max_valence: float | None = None,
    min_bpm: int | None = None,
    max_bpm: int | None = None,
    min_play_count: int | None = None,
    never_played: bool = False,
    rediscover: bool = False,
    emotional_tag: str | None = None,
    genre_tag: str | None = None,
    missing_metadata: bool = False,
    missing_caption: bool = False,
    artist_include: str | None = None,
    artist_exclude: str | None = None,
    mtime_min_days: int | None = None,
    mtime_max_days: int | None = None,
    summary: bool = False,
):
    """List songs with filtering, search, sorting, and pagination."""
    if page < 1 or not 1 <= page_size <= 200:
        raise HTTPException(status_code=422, detail="page must be positive and page_size must be between 1 and 200")
    conn = database.get_connection()
    try:
        clauses = []
        params = []

        if missing_metadata:
            clauses.append("(artist IS NULL OR artist = '' OR title IS NULL OR title = '')")

        if missing_caption:
            clauses.append("(ai_description IS NULL OR ai_description = '')")

        if search:
            clauses.append("(LOWER(title) LIKE ? OR LOWER(artist) LIKE ? OR LOWER(lyrics) LIKE ?)")
            params.extend([f"%{search.lower()}%"] * 3)

        if cluster_id is not None:
            clauses.append("cluster_id = ?")
            params.append(cluster_id)

        if min_energy is not None:
            clauses.append("energy >= ?")
            params.append(min_energy)
        if max_energy is not None:
            clauses.append("energy <= ?")
            params.append(max_energy)

        if min_valence is not None:
            clauses.append("valence >= ?")
            params.append(min_valence)
        if max_valence is not None:
            clauses.append("valence <= ?")
            params.append(max_valence)

        if min_bpm is not None:
            clauses.append("bpm >= ?")
            params.append(min_bpm)
        if max_bpm is not None:
            clauses.append("bpm <= ?")
            params.append(max_bpm)

        if min_play_count is not None:
            clauses.append("play_count >= ?")
            params.append(min_play_count)

        if never_played:
            clauses.append("(play_count = 0 OR play_count IS NULL)")

        if rediscover:
            clauses.append("(last_played IS NULL OR last_played < datetime('now', '-30 days'))")

        if artist_include:
            parts = [a.strip() for a in artist_include.split(",") if a.strip()]
            if parts:
                inclauses = " OR ".join("LOWER(artist) LIKE ?" for _ in parts)
                clauses.append(f"({inclauses})")
                params.extend([f"%{p.lower()}%" for p in parts])

        if artist_exclude:
            parts = [a.strip() for a in artist_exclude.split(",") if a.strip()]
            if parts:
                exclauses = " AND ".join("(LOWER(artist) NOT LIKE ?)" for _ in parts)
                clauses.append(f"({exclauses})")
                params.extend([f"%{p.lower()}%" for p in parts])

        if mtime_min_days is not None:
            clauses.append("(file_mtime IS NOT NULL AND file_mtime <= ?)")
            params.append(time.time() - mtime_min_days * 86400)

        if mtime_max_days is not None:
            clauses.append("(file_mtime IS NOT NULL AND file_mtime >= ?)")
            params.append(time.time() - mtime_max_days * 86400)

        if emotional_tag:
            clauses.append("emotional_tags LIKE ?")
            params.append(f'%"{emotional_tag}"%')

        if genre_tag:
            clauses.append("genre_tags LIKE ?")
            params.append(f'%"{genre_tag}"%')

        where = "WHERE " + " AND ".join(clauses) if clauses else ""

        valid_sort = {
            "title", "artist", "energy", "valence", "bpm", "id",
            "play_count", "skip_count", "avg_completion", "complete_count",
            "last_played", "added_at", "duration_secs", "instrumental",
        }
        if sort_by not in valid_sort:
            sort_by = "title"
        dir_ = "DESC" if sort_dir == "desc" else "ASC"
        if sort_by == "instrumental":
            order = f"ORDER BY (CASE WHEN lyrics IS NULL OR lyrics = '' THEN 0 ELSE (LENGTH(lyrics) - LENGTH(REPLACE(lyrics, ' ', '')) + 1) END) {dir_}"
        else:
            order = f"ORDER BY {sort_by} {dir_}, id ASC"

        offset = (page - 1) * page_size
        columns = ("id, artist, title, album, duration_secs, bpm, energy, valence, cluster_id, "
                   "user_tags, user_notes, play_count, skip_count, complete_count, avg_completion, "
                   "last_played, added_at, ingest_phase, keyscale, timesignature, vocal_language, "
                   "dj_effect_eligible") if summary else "*"
        rows = conn.execute(
            f"SELECT {columns} FROM songs {where} {order} LIMIT ? OFFSET ?",
            params + [page_size, offset],
        ).fetchall()
        total = conn.execute(
            f"SELECT COUNT(*) as cnt FROM songs {where}",
            params,
        ).fetchone()["cnt"]
        total_pages = max(1, (total + page_size - 1) // page_size)
        return {
            "items": [dict(r) for r in rows],
            "total": total,
            "page": page,
            "total_pages": total_pages,
        }
    finally:
        conn.close()


@app.get("/api/songs/{song_id:int}")
def get_song(song_id: int):
    song = database.get_song(song_id)
    if not song:
        return {"error": "Song not found"}
    return song


@app.post("/api/songs/by-ids")
def get_songs_by_ids(req: SongsByIdsRequest):
    """Batch fetch song summaries (minimal fields) for the constellation sidebar."""
    if not req.song_ids:
        return {"songs": []}
    ids = req.song_ids[:200]
    conn = database.get_connection()
    try:
        placeholders = ",".join("?" * len(ids))
        rows = conn.execute(
            f"SELECT id, title, artist, energy, valence FROM songs WHERE id IN ({placeholders})",
            ids,
        ).fetchall()
        songs = [
            {
                "id": r["id"],
                "title": r["title"],
                "artist": r["artist"],
                "energy": r["energy"],
                "valence": r["valence"],
            }
            for r in rows
        ]
        order = {sid: i for i, sid in enumerate(ids)}
        songs.sort(key=lambda s: order.get(s["id"], 1_000_000))
        return {"songs": songs}
    finally:
        conn.close()


# ── Lyrics Timing ─────────────────────────────────────────


@app.get("/api/songs/{song_id:int}/lyrics-timing")
def get_lyrics_timing(song_id: int):
    """Return per-line timed lyrics data from WhisperX alignment.

    Returns {lines: [...], language, duration_ms} if timing data exists,
    or {lines: None} if not yet generated.
    """
    path = os.path.join(config.LYRICS_TIMING_DIR, f"{song_id}.json")
    if not os.path.exists(path):
        return {"lines": None}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        return {"lines": None, "error": str(e)}


@app.get("/api/lyrics-timing/status")
def lyrics_timing_status():
    """Return counts of songs with/without lyrics timing data."""
    conn = database.get_connection()
    try:
        total = conn.execute(
            "SELECT COUNT(*) FROM songs WHERE lyrics IS NOT NULL AND lyrics != '' AND lyrics != 'lyrics not found' AND lyrics != 'TODO'"
        ).fetchone()[0]
    finally:
        conn.close()

    timed = 0
    if os.path.exists(config.LYRICS_TIMING_DIR):
        timed = len([f for f in os.listdir(config.LYRICS_TIMING_DIR) if f.endswith(".json")])

    return {
        "total_with_lyrics": total,
        "timed": timed,
        "remaining": total - timed,
    }


@app.get("/api/clusters")
def list_clusters():
    """Return cluster IDs with auto-generated names and song counts."""
    conn = database.get_connection()
    try:
        rows = conn.execute(
            "SELECT cluster_id, COUNT(*) as song_count FROM songs "
            "WHERE cluster_id >= 0 GROUP BY cluster_id ORDER BY cluster_id"
        ).fetchall()

        # Generate cluster names from most common tags per cluster
        clusters = []
        for r in rows:
            cid = r["cluster_id"]
            tag_rows = conn.execute(
                "SELECT emotional_tags, genre_tags FROM songs WHERE cluster_id = ?",
                (cid,),
            ).fetchall()
            tag_counter = {}
            for tr in tag_rows:
                for col in ("emotional_tags", "genre_tags"):
                    try:
                        for tag in json.loads(tr[col] or "[]"):
                            tag_counter[tag] = tag_counter.get(tag, 0) + 1
                    except (json.JSONDecodeError, TypeError):
                        pass
            sorted_tags = sorted(tag_counter, key=tag_counter.get, reverse=True)
            top = sorted_tags[:2]
            name = " / ".join(t.title() for t in top) if top else f"Cluster {cid}"

            clusters.append({
                "id": cid,
                "name": name,
                "count": r["song_count"],
            })
        return clusters
    finally:
        conn.close()


@app.post("/api/chroma/dedup")
def chroma_dedup():
    """Remove duplicate entries from ChromaDB songs collection."""
    try:
        client = get_chroma_client()
        collection = client.get_collection("songs")
        all_data = collection.get(include=["embeddings", "metadatas"])
        id_counts = {}
        for id_str in all_data["ids"]:
            id_counts[id_str] = id_counts.get(id_str, 0) + 1
        duplicates = {sid: cnt for sid, cnt in id_counts.items() if cnt > 1}
        removed = {}
        for song_id, count in duplicates.items():
            existing = collection.get(ids=[song_id], include=["embeddings", "metadatas"])
            if existing and existing.get("embeddings") is not None and len(existing["embeddings"]) > 0 and existing["embeddings"][0] is not None:
                collection.delete(ids=[song_id])
                collection.upsert(
                    ids=[song_id],
                    embeddings=[existing["embeddings"][0]],
                    metadatas=existing["metadatas"][0] if existing["metadatas"] else {},
                )
                removed[song_id] = count - 1
        final_count = collection.count()
        return {"removed": removed, "total_removed": sum(removed.values()), "final_count": final_count}
    except Exception as e:
        return {"error": str(e)}


@app.get("/api/tags")
def list_tags():
    """Return all unique emotional, genre, and instrument tags across all songs."""
    conn = database.get_connection()
    try:
        rows = conn.execute(
            "SELECT emotional_tags, genre_tags, instrument_tags FROM songs "
            "WHERE ingest_phase = 'clustered'"
        ).fetchall()
        emotional = set()
        genre = set()
        instrument = set()
        for r in rows:
            try:
                for t in json.loads(r["emotional_tags"] or "[]"):
                    if t: emotional.add(t)
            except (json.JSONDecodeError, TypeError):
                pass
            try:
                for t in json.loads(r["genre_tags"] or "[]"):
                    if t: genre.add(t)
            except (json.JSONDecodeError, TypeError):
                pass
            try:
                for t in json.loads(r["instrument_tags"] or "[]"):
                    if t: instrument.add(t)
            except (json.JSONDecodeError, TypeError):
                pass
        return {
            "emotional": sorted(emotional),
            "genre": sorted(genre),
            "instrument": sorted(instrument),
        }
    finally:
        conn.close()


@app.get("/api/songs/{song_id:int}/art.jpg")
def get_song_art(song_id: int):
    """Serve album art for a song."""
    from fastapi.responses import FileResponse
    song = database.get_song(song_id)
    if not song:
        return {"error": "Song not found"}
    art_file = song.get("art_file")
    if not art_file:
        return {"error": "No album art"}
    art_path = os.path.join(config.DATA_DIR, art_file)
    if not os.path.exists(art_path):
        return {"error": "Art file not found"}
    return FileResponse(art_path, media_type="image/jpeg")


@app.post("/api/songs/{song_id:int}/extract-art")
def extract_song_art(song_id: int):
    """Extract album art from MP3 ID3 tags."""
    from ingest.tags import extract_album_art
    song = database.get_song(song_id)
    if not song:
        return {"error": "Song not found"}
    filepath = song.get("filepath")
    if not filepath or not os.path.exists(filepath):
        return {"error": "File not found"}
    art_path = extract_album_art(filepath, config.ART_DIR, song_id)
    if art_path:
        database.update_song(song_id, art_file=art_path)
        return {"status": "extracted", "art_file": art_path}
    return {"status": "no_art_found"}


@app.get("/api/songs/neutral")
def neutral_songs(n: int = 20):
    return database.get_neutral_centroid_songs(n)


@app.get("/api/songs/recently-played")
def recently_played(limit: int = 20):
    """Get recently played distinct songs."""
    conn = database.get_connection()
    try:
        rows = conn.execute(
            """SELECT DISTINCT s.id, s.artist, s.title, s.energy, s.valence, s.bpm, s.duration_secs,
                      pe.played_at, pe.signal
               FROM play_events pe
               JOIN songs s ON pe.song_id = s.id
               WHERE pe.signal IN ('playing', 'completed')
               ORDER BY pe.played_at DESC
               LIMIT ?""",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@app.get("/api/songs/prior")
def prior_songs():
    """Get the last 3 distinct played songs (excluding current)."""
    p = player_engine.get_player()
    current_id = p.get_current_song_id() or -1
    conn = database.get_connection()
    try:
        rows = conn.execute(
            """SELECT s.id, s.artist, s.title, s.energy, s.valence, s.bpm,
                      s.duration_secs, s.play_count, MAX(pe.played_at) AS last_played
               FROM play_events pe
               JOIN songs s ON pe.song_id = s.id
               WHERE pe.signal IN ('playing', 'completed')
                 AND s.id != ?
               GROUP BY s.id
               ORDER BY last_played DESC
               LIMIT 3""",
            (current_id or -1,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@app.post("/api/songs/{song_id:int}/blacklist")
def blacklist_song(song_id: int, req: BlacklistRequest = None):
    """Add a song to the blacklist with a level."""
    song = database.get_song(song_id)
    if not song:
        return {"error": "Song not found"}
    level = req.level if req else "never_play"
    reason = req.reason if req else "user"
    mood = req.mood if req else None
    artist = req.artist if req else None
    cluster_ids = req.cluster_ids if req else None

    # Compute expires_at for time-based levels
    expires_at = None
    if level == "avoid_week":
        from datetime import datetime, timedelta
        expires_at = (datetime.now() + timedelta(days=7)).isoformat()
    elif level == "avoid_today":
        from datetime import datetime, timedelta
        expires_at = (datetime.now() + timedelta(days=1)).isoformat()

    database.blacklist_song(song_id, level=level, reason=reason, mood=mood, artist=artist, cluster_ids=json.dumps(cluster_ids) if cluster_ids else None, expires_at=expires_at)
    broadcast("song_blacklisted", {"song_id": song_id, "level": level})
    return {"status": "blacklisted", "song_id": song_id, "level": level}


@app.delete("/api/songs/{song_id:int}/blacklist")
def unblacklist_song(song_id: int):
    """Remove a song from the blacklist."""
    database.unblacklist_song(song_id)
    return {"status": "unblacklisted", "song_id": song_id}


# ============================================================
# Library Verify — orphan detection & file matching
# ============================================================

@app.get("/api/library/verify")
def library_verify():
    """Compare DB songs against filesystem. Returns orphaned DB entries and unregistered MP3 files."""
    import time as _time
    start = _time.time()
    music_dir = config.MUSIC_DIR

    # 1) Orphaned DB entries — songs whose filepath no longer exists on disk
    all_filepaths = database.get_all_filepaths()
    orphaned = []
    for song_id, fp in all_filepaths:
        if not os.path.exists(fp):
            song = database.get_song(song_id)
            if song:
                orphaned.append({
                    "id": song["id"],
                    "filepath": song["filepath"],
                    "artist": song.get("artist") or "",
                    "title": song.get("title") or "",
                    "file_hash": song.get("file_hash") or "",
                    "play_count": song.get("play_count") or 0,
                    "last_played": song.get("last_played"),
                })

    # 2) Unregistered files — MP3s on disk not in DB
    from ingest.scanner import find_audio_files, compute_file_hash
    disk_files = find_audio_files(music_dir)
    known_paths = {compute_file_hash(fp) for _, fp in all_filepaths}
    unregistered = []
    for fp in disk_files:
        if compute_file_hash(fp) not in known_paths:
            fsize = 0
            try:
                fsize = os.path.getsize(fp)
            except OSError:
                pass
            unregistered.append({
                "filepath": fp,
                "filename": os.path.basename(fp),
                "size": fsize,
            })

    elapsed = round(_time.time() - start, 2)
    return {
        "orphaned": orphaned,
        "unregistered": unregistered,
        "stats": {
            "orphaned_count": len(orphaned),
            "unregistered_count": len(unregistered),
            "total_db_songs": len(all_filepaths),
            "total_disk_files": len(disk_files),
            "elapsed": elapsed,
        },
    }


@app.post("/api/library/auto-match")
def library_auto_match():
    """Propose matches between orphaned DB entries and unregistered files.

    Read-only: nothing is written here. The client shows the proposals and
    applies the ones the user accepts through /api/library/confirm-match.
    """
    from ingest.metadata import normalize_filename, _find_best_match
    from ingest.scanner import compute_file_hash

    # Get current orphaned and unregistered
    all_filepaths = database.get_all_filepaths()
    known_paths = {compute_file_hash(fp) for _, fp in all_filepaths}

    # Build orphan list
    orphaned = []
    for song_id, fp in all_filepaths:
        if not os.path.exists(fp):
            song = database.get_song(song_id)
            if song:
                orphaned.append({
                    "id": song["id"],
                    "filepath": song["filepath"],
                    "artist": song.get("artist") or "",
                    "title": song.get("title") or "",
                })

    # Build unregistered list indexed by normalized stem
    from ingest.scanner import find_audio_files
    disk_files = find_audio_files(config.MUSIC_DIR)
    # normalized_stem -> [filepath, ...]. Same-named files in different folders
    # share a key; the matcher treats that as ambiguous instead of guessing.
    unregistered_stems = {}
    unregistered_total = 0
    for fp in disk_files:
        if compute_file_hash(fp) not in known_paths:
            stem = os.path.splitext(os.path.basename(fp))[0]
            unregistered_stems.setdefault(normalize_filename(stem), []).append(fp)
            unregistered_total += 1

    # Match each orphan against unregistered files
    matched = []
    matched_file_paths = set()
    unmatched_orphans = []
    for o in orphaned:
        old_stem = os.path.splitext(os.path.basename(o["filepath"]))[0]
        norm_old = normalize_filename(old_stem)
        # Use artist-title if available for better matching
        if o["artist"] and o["title"]:
            search_key = normalize_filename(f"{o['artist']} - {o['title']}")
        else:
            search_key = norm_old
        best_path, best_score = _find_best_match(search_key, unregistered_stems)
        if best_path and best_score >= 0.5:
            # Skip if another DB song already owns this path
            existing = database.get_song_by_filepath(best_path)
            if existing and existing["id"] != o["id"]:
                o_with_reason = dict(o)
                o_with_reason["reason"] = f"filepath owned by song {existing['id']}"
                unmatched_orphans.append(o_with_reason)
                continue
            # Remove the proposed path so it can't be offered to another orphan
            norm_best = normalize_filename(os.path.splitext(os.path.basename(best_path))[0])
            remaining = [path for path in unregistered_stems.get(norm_best, []) if path != best_path]
            if remaining:
                unregistered_stems[norm_best] = remaining
            else:
                unregistered_stems.pop(norm_best, None)
            matched.append({
                "orphan_id": o["id"],
                "old_filepath": o["filepath"],
                "new_filepath": best_path,
                "score": round(best_score, 2),
                "artist": o["artist"],
                "title": o["title"],
            })
            matched_file_paths.add(compute_file_hash(best_path))
        else:
            unmatched_orphans.append(o)

    # Remaining unregistered files after matches
    remaining_unregistered = []
    for fp in disk_files:
        path_hash = compute_file_hash(fp)
        if path_hash not in known_paths and path_hash not in matched_file_paths:
            fsize = 0
            try:
                fsize = os.path.getsize(fp)
            except OSError:
                pass
            remaining_unregistered.append({
                "filepath": fp,
                "filename": os.path.basename(fp),
                "size": fsize,
            })

    return {
        "matched": matched,
        "match_count": len(matched),
        "applied": False,
        "unmatched_orphans": unmatched_orphans,
        "unregistered_remaining": remaining_unregistered,
        "stats": {
            "orphaned_total": len(orphaned),
            "unregistered_total": unregistered_total,
            "matched": len(matched),
            "unmatched_orphans": len(unmatched_orphans),
            "remaining_files": len(remaining_unregistered),
        },
    }


def _validate_filepath_in_music_dir(filepath: str) -> str:
    """Resolve and validate that a filepath is within MUSIC_DIR. Returns the resolved path."""
    resolved = os.path.realpath(filepath)
    music_dir = os.path.realpath(config.MUSIC_DIR)
    # Compare whole path components: a plain prefix test would accept a
    # sibling such as "audio_files_old". normcase handles Windows casing.
    folder, candidate = os.path.normcase(music_dir), os.path.normcase(resolved)
    try:
        inside = candidate != folder and os.path.commonpath([folder, candidate]) == folder
    except ValueError:  # different drives
        inside = False
    if not inside:
        raise HTTPException(status_code=403, detail="Filepath is outside the music directory")
    return resolved


def _music_dir_has_audio() -> bool:
    """True when the configured music folder exists and holds at least one audio file."""
    from ingest.scanner import AUDIO_EXTS
    for _root, _dirs, filenames in os.walk(config.MUSIC_DIR):
        if any(os.path.splitext(name)[1].lower() in AUDIO_EXTS for name in filenames):
            return True
    return False


@app.post("/api/library/confirm-match")
def library_confirm_match(req: dict):
    """Manually confirm a match: pair an orphaned DB entry with an unregistered file."""
    orphan_id = req.get("orphan_id")
    filepath = req.get("filepath")
    if not orphan_id or not filepath:
        raise HTTPException(status_code=400, detail="orphan_id and filepath required")
    resolved = _validate_filepath_in_music_dir(filepath)
    if not os.path.exists(resolved):
        raise HTTPException(status_code=404, detail=f"File not found: {resolved}")

    song = database.get_song(orphan_id)
    if not song:
        raise HTTPException(status_code=404, detail=f"Song {orphan_id} not found in database")

    existing = database.get_song_by_filepath(resolved)
    if existing and existing["id"] != orphan_id:
        raise HTTPException(status_code=409, detail=f"Filepath already owned by song {existing['id']}")

    from ingest.scanner import compute_file_hash
    new_hash = compute_file_hash(resolved)
    database.update_song(orphan_id, filepath=resolved, file_hash=new_hash)
    return {"status": "matched", "song_id": orphan_id, "new_filepath": resolved}


@app.delete("/api/songs/{song_id:int}")
def library_delete_song(song_id: int):
    """Delete a song from the database and ChromaDB."""
    deleted = database.delete_song(song_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Song not found")

    # Remove from ChromaDB collections
    try:
        client = get_chroma_client()
        for col_name in ["songs", config.MUQ_AUDIO_COLLECTION]:
            try:
                col = client.get_or_create_collection(col_name)
                col.delete(ids=[str(song_id)])
            except Exception:
                pass
    except Exception:
        pass

    return {
        "status": "deleted",
        "song_id": song_id,
        "filepath": deleted.get("filepath"),
    }


@app.post("/api/library/add-unregistered")
def library_add_unregistered(req: dict):
    """Add an unregistered MP3 file as a new song."""
    filepath = req.get("filepath")
    if not filepath:
        raise HTTPException(status_code=400, detail="filepath required")
    resolved = _validate_filepath_in_music_dir(filepath)
    if not os.path.exists(resolved):
        raise HTTPException(status_code=404, detail=f"File not found: {resolved}")

    # Check if already in DB
    existing = database.get_song_by_filepath(resolved)
    if existing:
        raise HTTPException(status_code=409, detail=f"File already in database (song {existing['id']})")

    from ingest.scanner import compute_file_hash, parse_filename
    file_hash = compute_file_hash(resolved)
    parsed = parse_filename(resolved)

    database.add_song(resolved, file_hash)
    # Fetch the newly added song to get its ID
    new_song = database.get_song_by_filepath(resolved)
    if new_song:
        database.update_song(
            new_song["id"],
            artist=parsed.get("artist"),
            title=parsed.get("title"),
            ingest_phase="raw",
        )

    return {
        "status": "added",
        "song_id": new_song["id"] if new_song else None,
        "artist": parsed.get("artist"),
        "title": parsed.get("title"),
    }


@app.post("/api/library/delete-all-orphaned")
def library_delete_all_orphaned(expected_count: int | None = Query(None)):
    """Delete all orphaned DB entries (songs whose files are missing).

    Deleting a song also removes its history, so this refuses to run when the
    music folder itself is missing or empty (an unmounted drive or a wrong
    RADIO_MUSIC_DIR would otherwise make every song look orphaned), and when
    the caller confirmed a different number of songs than would be deleted.
    """
    if not _music_dir_has_audio():
        raise HTTPException(
            status_code=409,
            detail="The music folder is missing or has no audio files. Nothing was deleted; "
                   "check that the library is available before removing orphaned songs.")
    all_filepaths = database.get_all_filepaths()
    orphan_ids = []
    for song_id, fp in all_filepaths:
        if not os.path.exists(fp):
            orphan_ids.append(song_id)

    if expected_count is not None and expected_count != len(orphan_ids):
        raise HTTPException(
            status_code=409,
            detail=f"The library changed: {len(orphan_ids)} songs are orphaned now, not "
                   f"{expected_count}. Nothing was deleted; review the list again.")
    if not orphan_ids:
        return {"status": "none", "deleted": 0}

    deleted = database.delete_songs_batch(orphan_ids)

    # Remove from ChromaDB
    try:
        client = get_chroma_client()
        for col_name in ["songs", config.MUQ_AUDIO_COLLECTION]:
            try:
                col = client.get_or_create_collection(col_name)
                col.delete(ids=[str(sid) for sid in orphan_ids])
            except Exception:
                pass
    except Exception:
        pass

    return {"status": "deleted", "deleted": len(deleted), "song_ids": orphan_ids}


# ============================================================
# Collections
# ============================================================

@app.get("/api/collections")
def list_collections():
    """List all collections, each marked when it syncs with phones."""
    shared = PortableProfileStore.shared_collection_ids()
    return {"collections": [{**c, "synced": c["id"] in shared} for c in database.get_collections()]}


@app.put("/api/collections/{collection_id:int}/sync")
def set_collection_sync(collection_id: int, req: CollectionSyncRequest):
    """Share a collection with paired phones, or stop syncing it here (phones keep their copy)."""
    store = PortableProfileStore()
    if req.enabled:
        if req.keep is None and (conflict := store.reshare_conflict(collection_id)):
            return {"synced": False, "conflict": conflict}
        try:
            playlist_id = store.share_collection(collection_id, keep=req.keep or "desktop")
        except ValueError as exc:
            if "Collection is missing" in str(exc):
                raise HTTPException(404, "Collection not found")
            raise HTTPException(409, str(exc))
        return {"synced": True, "playlist_id": playlist_id}
    store.unshare_collection(collection_id)
    return {"synced": False}


@app.post("/api/collections")
def create_collection(req: CollectionCreateRequest):
    """Create a new collection."""
    cid = database.create_collection(req.name, req.description)
    return {"status": "created", "collection_id": cid}


@app.put("/api/collections/{collection_id:int}")
def update_collection(collection_id: int, req: CollectionUpdateRequest):
    """Update a collection's metadata."""
    database.update_collection(collection_id, name=req.name, description=req.description)
    return {"status": "updated"}


@app.delete("/api/collections/{collection_id:int}")
def delete_collection(collection_id: int):
    """Delete a collection."""
    database.delete_collection(collection_id)
    return {"status": "deleted"}


@app.get("/api/collections/{collection_id:int}/songs")
def get_collection_songs(collection_id: int):
    """Get songs in a collection."""
    songs = database.get_collection_songs(collection_id)
    return {"songs": songs}


@app.post("/api/collections/{collection_id:int}/songs")
def add_to_collection(collection_id: int, req: CollectionAddSongRequest):
    """Add a song to a collection."""
    database.add_to_collection(collection_id, req.song_id, req.position)
    return {"status": "added"}


@app.delete("/api/collections/{collection_id:int}/songs/{song_id:int}")
def remove_from_collection(collection_id: int, song_id: int):
    """Remove a song from a collection."""
    database.remove_from_collection(collection_id, song_id)
    return {"status": "removed"}


@app.put("/api/collections/{collection_id:int}/reorder")
def reorder_collection(collection_id: int, req: CollectionReorderRequest):
    """Reorder songs in a collection."""
    database.reorder_collection(collection_id, req.song_ids)
    return {"status": "reordered"}


@app.get("/api/blacklist")
def get_blacklist():
    """Get all blacklisted songs."""
    return database.get_blacklisted()


@app.put("/api/songs/{song_id:int}/tags")
def update_song_tags(song_id: int, req: TagsRequest):
    """Update user tags and notes for a song."""
    song = database.get_song(song_id)
    if not song:
        return {"error": "Song not found"}
    updates = {}
    if req.user_tags is not None:
        updates["user_tags"] = json.dumps(req.user_tags) if isinstance(req.user_tags, list) else req.user_tags
    if req.user_notes is not None:
        updates["user_notes"] = req.user_notes
    if updates:
        database.update_song(song_id, **updates)
    return {"status": "updated", "song_id": song_id}


@app.get("/api/songs/{song_id:int}/metadata-source")
def get_metadata_source(song_id: int):
    """Get current metadata from source files (ID3 tags + acestep JSON)."""
    from ingest.metadata import load_all_metadata

    song = database.get_song(song_id)
    if not song:
        return {"error": "Song not found"}

    filepath = song.get("filepath", "")
    result = {"db": song}

    # Read ID3 tags from MP3
    try:
        from ingest.tags import extract_tags
        id3 = extract_tags(filepath)
        result["id3"] = {k: v for k, v in id3.items() if v}
    except Exception as e:
        result["id3_error"] = str(e)

    # Read acestep JSON
    try:
        all_meta = load_all_metadata()
        from ingest.metadata import get_metadata_for_mp3
        ace = get_metadata_for_mp3(filepath, all_meta)
        if ace:
            result["acestep"] = {k: v for k, v in ace.items() if v}
    except Exception as e:
        result["acestep_error"] = str(e)

    return result


@app.put("/api/songs/{song_id:int}/metadata")
def update_song_metadata(song_id: int, req: MetadataUpdateRequest):
    """Update metadata for a song and persist to source files (MP3 ID3 + acestep JSON).

    If artist or title changes, the MP3 file and acestep JSON are renamed
    to match the new name, and the DB filepath is updated.

    Writes to three places:
    1. MP3 ID3 tags (artist, title, album)
    2. Acestep JSON (bpm, duration, keyscale, lyrics, caption, etc.)
    3. Database (all fields + filepath if renamed)
    """
    song = database.get_song(song_id)
    if not song:
        return {"error": "Song not found"}

    # Build DB update dict
    db_updates = {}
    if req.artist is not None:
        db_updates["artist"] = req.artist.strip() or None
    if req.title is not None:
        db_updates["title"] = req.title.strip() or None
    if req.album is not None:
        db_updates["album"] = req.album.strip() or None
    if req.bpm is not None:
        db_updates["bpm"] = req.bpm
    if req.duration_secs is not None:
        db_updates["duration_secs"] = req.duration_secs
    if req.keyscale is not None:
        db_updates["keyscale"] = req.keyscale.strip() or None
    if req.timesignature is not None:
        db_updates["timesignature"] = req.timesignature.strip() or None
    if req.vocal_language is not None:
        db_updates["vocal_language"] = req.vocal_language.strip() or None
    if req.lyrics is not None:
        db_updates["lyrics"] = req.lyrics or None
    if req.caption is not None:
        db_updates["ai_description"] = req.caption.strip() or None

    # Check if artist or title changed (triggers file rename)
    old_artist = (song.get("artist") or "").strip()
    old_title = (song.get("title") or "").strip()
    new_artist = req.artist.strip() if req.artist is not None else old_artist
    new_title = req.title.strip() if req.title is not None else old_title
    name_changed = (new_artist != old_artist) or (new_title != old_title)

    # Persist to source files
    filepath = song.get("filepath", "")
    id3_result = {"status": "skipped"}
    ace_result = {"status": "skipped"}
    rename_result = {"mp3": {"status": "skipped"}, "json": {"status": "skipped"}}

    if filepath:
        # Rename MP3 and JSON files if artist/title changed
        if name_changed:
            try:
                from ingest.metadata_writer import rename_song_files
                rename_result = rename_song_files(filepath, new_artist, new_title)
                # Update filepath to the new path
                new_filepath = rename_result.get("mp3", {}).get("new_path")
                if new_filepath:
                    db_updates["filepath"] = new_filepath
                    from ingest.scanner import compute_file_hash
                    db_updates["file_hash"] = compute_file_hash(new_filepath)
            except Exception as e:
                logger.error("Failed to rename song files: %s", e)
                rename_result = {"mp3": {"status": "error", "reason": str(e)}, "json": {"status": "error", "reason": str(e)}}

        # Determine the current filepath (may have been updated by rename)
        current_filepath = db_updates.get("filepath", filepath)

        # Write ID3 tags
        try:
            from ingest.metadata_writer import write_id3_tags
            id3_result = write_id3_tags(
                current_filepath,
                artist=req.artist,
                title=req.title,
                album=req.album,
            )
        except Exception as e:
            id3_result = {"error": str(e)}

        # Write acestep JSON
        try:
            from ingest.metadata_writer import write_acestep_json
            ace_result = write_acestep_json(
                current_filepath,
                caption=req.caption,
                lyrics=req.lyrics,
                bpm=req.bpm,
                duration=req.duration_secs,
                keyscale=req.keyscale,
                timesignature=req.timesignature,
                vocal_language=req.vocal_language,
            )
        except Exception as e:
            ace_result = {"error": str(e)}

    # Update DB (including filepath if renamed)
    if db_updates:
        database.update_song(song_id, **db_updates)

    updated_song = database.get_song(song_id)
    return {
        "status": "updated",
        "song": updated_song,
        "id3": id3_result,
        "acestep": ace_result,
        "rename": rename_result,
    }


# ── DJ Effects ──────────────────────────────────────────────


@app.put("/api/songs/{song_id:int}/dj-effect-eligible")
def update_dj_effect_eligible(song_id: int, req: DjEffectEligibleRequest):
    """Toggle DJ effect eligibility for a song."""
    song = database.get_song(song_id)
    if not song:
        return {"error": "Song not found"}
    database.update_song(song_id, dj_effect_eligible=1 if req.eligible else 0)
    return {"status": "updated", "song_id": song_id, "eligible": req.eligible}


@app.get("/api/dj-effects/presets")
def get_dj_effect_presets():
    """List available DJ effect presets."""
    from engine.dj_effects import get_available_presets
    return get_available_presets()


@app.get("/api/dj-effects/cache-info")
def get_dj_effect_cache_info():
    """Get DJ effect cache statistics."""
    from engine.dj_effects import get_cache_stats
    return get_cache_stats()


@app.post("/api/dj-effects/generate/{song_id:int}")
def generate_dj_effect(song_id: int, body: dict):
    """Manually generate a DJ effect for a specific song."""
    preset_name = body.get("preset", database.get_setting("dj_effect_preset") or "slowed_reverb")
    from engine.dj_effects import get_or_generate
    song = database.get_song(song_id)
    if not song:
        return {"error": "Song not found"}
    filepath = song.get("filepath")
    if not filepath:
        return {"error": "No filepath for song"}
    import os as _os
    if not _os.path.exists(filepath):
        return {"error": "File not found"}
    try:
        effect_path = get_or_generate(filepath, song_id, preset_name)
        if effect_path:
            return {"status": "ok", "filepath": effect_path, "preset": preset_name}
        return {"error": "Effect generation failed"}
    except Exception as e:
        return {"error": str(e)}


# ============================================================
# Play Endpoints
# ============================================================



def _history_session_id():
    return player_engine.get_player()._current_session_id


def _session_database():
    return _get_queue_manager()._db


def _ensure_session():
    binding = player_engine.get_player()
    state = binding.service.store.begin_history_session(binding.session_id, binding.owner)
    return state['history_session_id']


def _close_current_session():
    binding = player_engine.get_player()
    database.close_session(binding._current_session_id)


@app.get("/api/play/status")
def play_status():
    p = player_engine.get_player()
    qm = _get_queue_manager()
    msm = _get_mood_state_machine()
    song_id = p.get_current_song_id()
    current_song = None
    if song_id:
        raw = database.get_song(song_id)
        if raw:
            current_song = dict(raw)

    # Get queue info
    with qm._condition:
        queue_preview = []
        for item in qm._get_display_queue(_locked=True)[:4]:
            if item.get("type") == "talk_segment":
                queue_preview.append({
                    "type": "talk_segment",
                    "segment_type": item.get("segment_type"),
                    "reason": item.get("reason", ""),
                    "slot": item.get("slot"),
                    "duration_secs": item.get("duration_secs", 0),
                    "song_id": None,
                    "artist": "",
                    "title": "",
                })
            else:
                queue_preview.append({
                    "song_id": item.get("song_id"),
                    "slot": item.get("slot"),
                    "reason": item.get("reason", ""),
                    "artist": item.get("artist", ""),
                    "title": item.get("title", ""),
                })

    # Get archetype
    archetype_name, archetype_metrics = archetype_engine.detect_archetype()

    current_mode = _session_database().get_setting("current_mode") or "radio"

    # Reliable position: use VLC position (0-1) * known db duration as fallback
    vlc_pos = p.get_position()
    vlc_time = p.get_time()
    vlc_length = p.get_length()
    song_duration_ms = (current_song.get("duration_secs") or 0) * 1000 if current_song else 0
    # If VLC length is unavailable/unreliable, use db duration
    if vlc_length <= 0 and song_duration_ms > 0:
        vlc_length = song_duration_ms
    # If VLC time is unavailable but position is known, compute from position
    if (vlc_time <= 0 or vlc_length <= 0) and vlc_pos > 0 and song_duration_ms > 0:
        vlc_time = int(vlc_pos * song_duration_ms)
        vlc_length = song_duration_ms

    # Check if a talk segment is pending (for frontend display)
    talk_segment_active = None
    with qm._condition:
        if qm._pending_talk_segments:
            seg = qm._pending_talk_segments[0]
            talk_segment_active = {
                "segment_type": seg.get("segment_type"),
                "reason": seg.get("reason", ""),
                "duration_secs": seg.get("duration_secs", 0),
            }

    # Get audio-reactive RMS from cached envelope
    position_pct = vlc_pos if vlc_pos > 0 else (vlc_time / max(vlc_length, 1))
    audio_rms = _get_current_audio_rms(position_pct)

    return {
        "is_playing": p.is_playing(),
        "current_song": current_song,
        "mood_state": msm.get_state(),
        "vibe_lock": msm.get_vibe_lock_info(),
        "position": vlc_pos,
        "position_ms": vlc_time,
        "duration_ms": vlc_length,
        "queue": queue_preview,
        "skip_streak": qm._skip_streak,
        "archetype": archetype_name,
        "archetype_metrics": archetype_metrics,
        "current_mode": current_mode,
        "audio_rms": audio_rms,
        "talk_segment_active": talk_segment_active,
        "talk_playing": p.is_talk_playing(),
        "hearted_this_play": database.has_signal_since_last_play(song_id, "hearted", session_id=_history_session_id()) if song_id else False,
        "thumbed_down_this_play": database.has_signal_since_last_play(song_id, "thumbed_down", session_id=_history_session_id()) if song_id else False,
    }


@app.post("/api/play/{song_id:int}")
def play_song(song_id: int):
    song = database.get_song(song_id)
    if not song:
        raise HTTPException(status_code=404, detail='Song not found')
    if not song.get('filepath') or not os.path.isfile(song['filepath']):
        raise HTTPException(status_code=404, detail='Media unavailable')
    success = player_engine.get_player().play_song(song_id)
    return {'status': 'preparing' if success else 'cancelled', 'song_id': song_id}


@app.post("/api/play/pause")
def pause_playback():
    """Pause playback (not toggle). Does nothing if already paused."""
    p = player_engine.get_player()
    if p.get_state() == "playing":
        p.pause()
    return {"status": p.get_state()}


@app.post("/api/play/resume")
def resume_playback():
    p = player_engine.get_player()
    state = p.get_state()
    if state == 'playing':
        return {'status': state, 'action': 'already_playing'}
    if state == 'paused':
        p.resume()
        return {'status': 'resuming', 'action': 'resumed'}
    if state == 'interrupted':
        return {'status': 'resuming', 'action': 'reconnected', 'session': p.reactivate()}
    result = p.next()
    return {'status': 'preparing', 'action': 'new_song', 'session': result}


@app.post("/api/play/seek")
def play_seek(req: SeekRequest):
    """Seek to a position in milliseconds."""
    p = player_engine.get_player()
    p.seek(req.ms)
    return {"status": "seeked", "ms": req.ms}


@app.post("/api/play/volume")
def set_volume(req: VolumeRequest):
    """Set player volume (0-100)."""
    p = player_engine.get_player()
    p.set_volume(req.volume)
    return {"status": "volume_set", "volume": req.volume}


@app.post("/api/play/volume-normalization")
def toggle_volume_normalization(enabled: bool = Query(True)):
    """Toggle volume normalization (ReplayGain-style)."""
    p = player_engine.get_player()
    p.set_normalization_enabled(enabled)
    return {"status": "set", "enabled": enabled}


@app.post("/api/play/eq")
def set_eq(req: EqRequest):
    """Set equalizer preset."""
    p = player_engine.get_player()
    p.set_eq_preset(req.preset)
    return {"status": "eq_set", "preset": req.preset}


@app.get("/api/play/eq")
def get_eq():
    """Get current equalizer preset."""
    p = player_engine.get_player()
    return {"preset": p.get_eq_preset() or "off"}


@app.get("/api/play/mode")
def get_play_mode():
    """Get current play mode (ai/shuffle/sequential)."""
    mode = _session_database().get_setting("play_mode") or "ai"
    return {"mode": mode}


@app.post("/api/play/mode")
def set_play_mode(req: PlayModeRequest):
    """Set play mode (ai/shuffle/sequential)."""
    if req.mode not in ("ai", "shuffle", "sequential"):
        return {"error": "Invalid mode. Must be 'ai', 'shuffle', or 'sequential'"}
    _session_database().set_setting("play_mode", req.mode)
    # Clear queue so the next rebuild picks up the new mode
    qm = _get_queue_manager()
    with qm._condition:
        qm._queue.clear()
    broadcast("play_mode_changed", {"mode": req.mode})
    return {"status": "set", "mode": req.mode}


@app.post("/api/play/next")
def play_next():
    p = player_engine.get_player()
    p.feedback('skipped')
    p.stop()
    return {'status': 'next'}


@app.post("/api/play/heart")
def heart_current():
    p = player_engine.get_player()
    result = p.feedback('hearted')
    return {'status': 'hearted', 'song_id': p.get_current_song_id(), **result}


@app.post("/api/songs/{song_id}/heart")
def heart_song_by_id(song_id: int):
    msm = _get_mood_state_machine()
    session_id = _history_session_id()
    song = database.get_song(song_id)
    if not song:
        raise HTTPException(status_code=404, detail="Song not found")
    if database.has_signal_since_last_play(song_id, "hearted", session_id=_history_session_id()):
        return {"status": "already_hearted", "song_id": song_id}
    database.record_play_event(
        song_id=song_id,
        session_id=session_id,
        signal="hearted",
        mood_state=msm.get_state(),
    )
    database.increment_replay_count(song_id)
    broadcast("song_hearted", {"song_id": song_id})
    return {"status": "hearted", "song_id": song_id}


@app.post("/api/play/thumbs-down")
def thumbs_down_current():
    p = player_engine.get_player()
    song_id = p.get_current_song_id()
    result = p.feedback('thumbed_down')
    if result.get('accepted') and song_id:
        qm = p.context.queue
        qm.reset_skip_streak()
        qm.record_action('thumbs_down', song_id, database.get_song(song_id), signal_type='thumbed_down')
        broadcast('song_thumbed_down', {'song_id': song_id})
        return {'status': 'thumbed_down', 'song_id': song_id, 'undo': qm.get_undo_state()}
    return {'status': 'already_thumbed_down' if song_id else 'no_song', 'song_id': song_id}


@app.post("/api/play/stop")
def stop_playback():
    p = player_engine.get_player()
    p.stop()
    _close_current_session()
    return {"status": "stopped"}


# ============================================================
# Queue Endpoints
# ============================================================

@app.get("/api/queue")
def get_queue():
    qm = _get_queue_manager()
    display_queue = qm._get_display_queue()

    # Add mood match scores when mood is active and MuQ is available
    mood_state = qm._mood.get_state()
    if mood_state and mood_state != "neutral" and config.MUQ_ENABLED:
        try:
            from llm.muq_engine import is_available
            if is_available():
                centroid = qm._mood.get_mood_centroid(mood_state)
                if centroid:
                    song_ids = [str(item["song_id"]) for item in display_queue if "song_id" in item]
                    if song_ids:
                        audio_collection = get_chroma_client().get_collection(config.MUQ_AUDIO_COLLECTION)
                        data = audio_collection.get(ids=song_ids, include=["embeddings"])
                        emb_map = {}
                        if data and data.get("ids"):
                            for i in range(len(data["ids"])):
                                emb_map[data["ids"][i]] = data["embeddings"][i]

                        from engine.utils import cosine_similarity
                        for item in display_queue:
                            sid = str(item.get("song_id", ""))
                            if sid in emb_map:
                                sim = cosine_similarity(centroid, emb_map[sid])
                                item["mood_match"] = round(sim * 100)
                            else:
                                item["mood_match"] = None
        except Exception:
            pass  # Best effort — don't fail the queue endpoint

    return display_queue


@app.get("/api/queue/status")
def get_queue_status():
    """Return queue status including rebuilding state."""
    qm = _get_queue_manager()
    with qm._condition:
        display_queue = qm._get_display_queue(_locked=True)
        return {
            "rebuilding": qm._rebuilding,
            "queue_size": len(display_queue),
            "queue": display_queue,
            "ai_queue_size": len(qm._queue),
            "manual_queue_size": len(qm._manual_queue),
            "pending_talk_segments": len(qm._pending_talk_segments),
        }


@app.post("/api/queue/pop-next")
def queue_pop_next():
    """Pop the next song from the recommendation queue."""
    qm = _get_queue_manager()
    pick = qm.pop_next()
    if pick:
        broadcast("queue_updated", {"queue": qm._get_display_queue()})
    return pick or {"error": "No recommendation available"}


@app.post("/api/queue/peek-next")
def queue_peek_next():
    """Peek at the next song without removing it."""
    qm = _get_queue_manager()
    with qm._condition:
        display_queue = qm._get_display_queue(_locked=True)
        if display_queue:
            return display_queue[0]
        return {"error": "Queue is empty"}


@app.post("/api/queue/clear")
def queue_clear():
    """Clear the recommendation queue and any pending talk segments."""
    qm = _get_queue_manager()
    qm.clear_queue()
    broadcast("queue_updated", {"queue": []})
    return {"status": "queue_cleared"}


@app.post("/api/queue/rebuild")
def queue_rebuild():
    """Force a queue rebuild in the background."""
    qm = _get_queue_manager()
    with qm._condition:
        qm._queue.clear()
        qm.request_rebuild()
    return {"status": "rebuild_started"}


@app.post("/api/queue/add/{song_id:int}")
def queue_add(song_id: int):
    """Add a song to the manual queue (survives AI rebuilds)."""
    song = database.get_song(song_id)
    if not song:
        return {"error": "Song not found"}
    qm = _get_queue_manager()
    res = qm.add_manual([song_id])
    if res["added"]:
        return {"status": "added", "song_id": song_id}
    return {"status": "already_queued", "song_id": song_id}


@app.delete("/api/queue/remove/{song_id:int}")
def queue_remove(song_id: int):
    """Remove a song from the manual queue."""
    qm = _get_queue_manager()
    removed = qm.remove_manual(song_id)
    if removed:
        return {"status": "removed", "song_id": song_id}
    return {"error": "Not in manual queue"}


@app.put("/api/queue/reorder")
def queue_reorder(req: ReorderRequest):
    """Reorder the queue by song_id list."""
    order = req.order
    if not order:
        return {"error": "No order provided"}
    qm = _get_queue_manager()
    display_queue = qm.reorder_display_queue(order)
    broadcast("queue_updated", {"queue": display_queue})
    return {"status": "reordered", "queue": display_queue}


@app.get("/api/queue/history")
def queue_history(limit: int = 30):
    """Get recent queue history (what was played in what order)."""
    conn = database.get_connection()
    try:
        rows = conn.execute(
            """SELECT qh.*, s.artist, s.title
               FROM queue_history qh
               LEFT JOIN songs s ON qh.song_id = s.id
               ORDER BY qh.played_at DESC
               LIMIT ?""",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@app.post("/api/queue/skip")
def queue_skip():
    p = player_engine.get_player()
    qm, msm = p.context.queue, p.context.mood
    song_id = p.get_current_song_id()
    elapsed, duration = p.get_time(), p.get_length()
    completed = duration > 0 and elapsed / duration >= .9
    result = p.feedback('completed' if completed else 'skipped')
    if result.get('accepted') and song_id and not completed:
        qm.record_action('skip', song_id, database.get_song(song_id),
                         signal_type='skip_early' if elapsed < 30000 else 'skip_late')
        if qm._skip_streak >= 3:
            mood = msm.check_auto_mood_shift([], qm._skip_streak)
            if mood:
                p.service.set_mood(p.session_id, p.owner, mood)
    # Retire this plan before the one explicit advancement. Natural completion
    # callbacks from the retired instance cannot consume another queue entry.
    p.stop()
    recovery_pick = None
    if qm._skip_streak >= 5:
        from engine.recovery import get_recovery_song
        excluded = set(qm._recently_recommended_ids)
        if song_id:
            excluded.add(song_id)
        song, recovery_type = get_recovery_song(current_song_id=song_id, exclude_ids=excluded)
        if song:
            recovery_pick = {'song_id': song['id'], 'slot': 'recovery',
                             'reason': f'Back to something reliable after {qm._skip_streak} skips.'}
    next_state = p.select_pick(recovery_pick) if recovery_pick else p.next()
    return {'status': 'skipped', 'skip_streak': qm._skip_streak,
            'show_feedback': qm._skip_streak >= 2, 'undo': qm.get_undo_state(), 'next': next_state}


@app.post("/api/queue/play-next")
def queue_play_next():
    p = player_engine.get_player()
    p.stop()
    return {'status': 'preparing', 'next': p.next()}


@app.post("/api/queue/replay")
def queue_replay():
    p = player_engine.get_player()
    result = p.replay()
    item = result.get('items', [])[result.get('active_index', 0)] if result.get('items') else {}
    song_id = item.get('song_id')
    if not song_id or result.get('status') not in ('playing', 'paused'):
        return {'error': 'No song to replay'}
    broadcast('song_replayed', {'song_id': song_id})
    return {'status': 'replaying', 'song_id': song_id}


@app.get("/api/queue/skip-streak")
def get_skip_streak():
    """Get the current skip streak count."""
    qm = _get_queue_manager()
    return {"skip_streak": qm._skip_streak}


# ── Skip Feedback ───────────────────────────────────────────
@app.post("/api/queue/skip-feedback")
def submit_skip_feedback(body: SkipFeedbackRequest):
    """Record skip feedback reason from the user.
    
    Supports temporal duration: "24h", "session", "permanent", or None (no suppression).
    """
    qm = _get_queue_manager()
    session_id = _history_session_id()
    if not session_id:
        return {"status": "no_session"}

    song_id = qm._current_song_id

    # Record feedback with duration
    database.record_skip_feedback(session_id, qm._skip_streak, body.reason, body.duration)

    # Apply temporal suppression based on duration
    if song_id and body.duration:
        if body.duration == "24h":
            database.add_song_suppression(song_id, body.reason, hours=24)
        elif body.duration == "session":
            database.add_song_suppression(song_id, body.reason, session_id=session_id)
        elif body.duration == "permanent":
            database.blacklist_song(song_id, level="never_play", reason=body.reason or "user_skip")

    # Record audio embedding for mood-specific repulsion
    if config.MUQ_ENABLED and qm._mood.get_state() != "neutral":
        if song_id:
            try:
                from llm.muq_engine import is_available
                if is_available():
                    song = database.get_song(song_id)
                    if song and song.get("filepath"):
                        _, audio_emb = _fetch_song_embeddings(song_id)
                        if audio_emb:
                            database.record_mood_skip_repulsion(
                                qm._mood.get_state(), body.reason,
                                song_id, audio_emb,
                            )
            except Exception:
                pass  # Best effort — don't fail the feedback submission

    return {"status": "recorded", "reason": body.reason, "duration": body.duration}


# ── Undo Actions ────────────────────────────────────────────
@app.post("/api/queue/undo-skip")
def undo_skip():
    """Undo the last skip: replay the skipped song."""
    qm = _get_queue_manager()
    result = qm.undo_skip()
    if result.get("success"):
        broadcast("song_undo", {"action": "skip", "song_id": result["song_id"]})
        broadcast("queue_updated", {"queue": qm._get_display_queue()})
    return result


@app.post("/api/queue/undo-thumbs-down")
def undo_thumbs_down():
    """Undo the last thumbs-down."""
    qm = _get_queue_manager()
    result = qm.undo_thumbs_down()
    if result.get("success"):
        broadcast("song_undo", {"action": "thumbs_down", "song_id": result["song_id"]})
    return result


@app.get("/api/queue/undo-state")
def get_undo_state():
    """Get the current undo state for the frontend."""
    qm = _get_queue_manager()
    return qm.get_undo_state()


# ── Sleep Timer ─────────────────────────────────────────────
@app.post("/api/sleep/timer")
def set_sleep_timer(body: SleepTimerRequest):
    """Start the sleep timer."""
    st = _get_sleep_timer()
    st.start(body.minutes, body.fade_seconds, body.switch_to_chill)
    return {"status": "started", "minutes": body.minutes, "fade_seconds": body.fade_seconds}


@app.delete("/api/sleep/timer")
def cancel_sleep_timer():
    """Cancel the sleep timer."""
    st = _get_sleep_timer()
    st.cancel()
    return {"status": "cancelled"}


@app.get("/api/sleep/timer")
def get_sleep_timer():
    """Get sleep timer status."""
    st = _get_sleep_timer()
    return st.get_status()


# ============================================================
# Mood Endpoints
# ============================================================

@app.get("/api/mood")
def get_mood():
    msm = _get_mood_state_machine()
    vibe_lock = msm.get_vibe_lock_info()
    return {
        "state": msm.get_state(),
        "vibe_lock_active": vibe_lock.get("active", False),
        "vibe_lock_songs_remaining": vibe_lock.get("songs_remaining", 0),
    }


@app.post("/api/mood/set")
def set_mood(req: MoodSetRequest):
    msm = _get_mood_state_machine()
    success = msm.set_state(req.state)
    if success:
        database.record_mood_change(_history_session_id(), req.state, source="button")
        return {"status": "mood_set", "state": req.state}
    return {"error": f"Unknown mood state: {req.state}"}


@app.post("/api/mood/vibe-lock/activate")
def activate_vibe_lock(req: VibeLockActivateRequest):
    """Activate vibe lock for a specific song.

    Stores both text and audio embeddings for the locked song.
    The audio embedding is used for Musically-similar recommendations.
    """
    msm = _get_mood_state_machine()
    song = database.get_song(req.song_id)
    if not song:
        return {"error": "Song not found"}

    text_embedding, audio_embedding = _fetch_song_embeddings(req.song_id)

    if text_embedding:
        msm.activate_vibe_lock(req.song_id, text_embedding, audio_embedding=audio_embedding)
        return {
            "status": "vibe_lock_active",
            "song_id": req.song_id,
            "expires_in_minutes": 30,
        }
    return {"error": "Could not get song embedding"}


@app.post("/api/mood/vibe-lock/deactivate")
def deactivate_vibe_lock():
    """Deactivate vibe lock."""
    msm = _get_mood_state_machine()
    msm.deactivate_vibe_lock()
    return {"status": "vibe_lock_deactivated"}


# ============================================================
# Session History + Stats + Similarity Endpoints
# ============================================================

@app.get("/api/sessions")
def list_sessions(limit: int = 20):
    """List past sessions with summary info."""
    conn = database.get_connection()
    try:
        rows = conn.execute(
            """SELECT s.id, s.started_at, s.ended_at, s.initial_mood, s.mood_changes,
                      s.session_type,
                      COUNT(pe.id) as song_count,
                      SUM(CASE WHEN pe.signal = 'completed' THEN 1 ELSE 0 END) as completed_count,
                      SUM(CASE WHEN pe.signal IN ('skip_early', 'skip_late') THEN 1 ELSE 0 END) as skip_count
               FROM sessions s
               LEFT JOIN play_events pe ON pe.session_id = s.id
               WHERE s.ended_at IS NOT NULL
               GROUP BY s.id
               ORDER BY s.started_at DESC
               LIMIT ?""",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@app.get("/api/sessions/{session_id}")
def get_session(session_id: int):
    """Get session detail with play events and mood changes."""
    conn = database.get_connection()
    try:
        session = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if not session:
            return {"error": "Session not found"}
        session = dict(session)
        # Parse mood_changes JSON
        if session.get("mood_changes"):
            import json as _json
            session["mood_changes"] = _json.loads(session["mood_changes"])
        # Get play events for this session
        events = conn.execute(
            """SELECT pe.*, s.artist, s.title FROM play_events pe
               LEFT JOIN songs s ON pe.song_id = s.id
               WHERE pe.session_id = ?
               ORDER BY pe.played_at""",
            (session_id,),
        ).fetchall()
        session["events"] = [dict(e) for e in events]
        # Compute duration
        if session.get("started_at") and session.get("ended_at"):
            from datetime import datetime as _dt
            start = _dt.fromisoformat(session["started_at"])
            end = _dt.fromisoformat(session["ended_at"])
            session["duration_secs"] = (end - start).total_seconds()
        return session
    finally:
        conn.close()


@app.get("/api/stats/overview")
def stats_overview():
    """Aggregated listening statistics."""
    conn = database.get_connection()
    try:
        total_plays = conn.execute("SELECT COUNT(*) as cnt FROM play_events").fetchone()["cnt"]
        completed = conn.execute("SELECT COUNT(*) as cnt FROM play_events WHERE signal = 'completed'").fetchone()["cnt"]
        skipped = conn.execute("SELECT COUNT(*) as cnt FROM play_events WHERE signal IN ('skip_early', 'skip_late')").fetchone()["cnt"]
        hearted = conn.execute("SELECT COUNT(*) as cnt FROM play_events WHERE signal = 'hearted'").fetchone()["cnt"]
        replayed = conn.execute("SELECT COUNT(*) as cnt FROM play_events WHERE signal = 'replayed'").fetchone()["cnt"]
        unique_songs = conn.execute("SELECT COUNT(DISTINCT song_id) as cnt FROM play_events").fetchone()["cnt"]
        total_songs = conn.execute("SELECT COUNT(*) as cnt FROM songs").fetchone()["cnt"]

        # Total listening time (prorated by completion_pct)
        listen_row = conn.execute(
            """SELECT COALESCE(SUM(s.duration_secs * COALESCE(pe.completion_pct, 100) / 100.0), 0) as secs FROM play_events pe
               JOIN songs s ON pe.song_id = s.id
               WHERE pe.signal IN ('completed', 'skip_early', 'skip_late')"""
        ).fetchone()
        total_listen_secs = listen_row["secs"]

        # Session stats
        session_count = conn.execute("SELECT COUNT(*) as cnt FROM sessions").fetchone()["cnt"]
        songs_per_session = round(total_plays / max(1, session_count), 1)

        # Top artists
        top_artists = conn.execute(
            """SELECT s.artist, COUNT(*) as cnt FROM play_events pe
               JOIN songs s ON pe.song_id = s.id
               WHERE s.artist IS NOT NULL AND pe.signal != 'playing'
               GROUP BY s.artist ORDER BY cnt DESC LIMIT 5"""
        ).fetchall()

        # Top songs
        top_songs = conn.execute(
            """SELECT s.artist, s.title, COUNT(*) as cnt FROM play_events pe
               JOIN songs s ON pe.song_id = s.id
               WHERE pe.signal != 'playing'
               GROUP BY pe.song_id ORDER BY cnt DESC LIMIT 5"""
        ).fetchall()

        # Listening by hour
        by_hour = conn.execute(
            """SELECT hour_of_day, COUNT(*) as cnt FROM play_events
               WHERE hour_of_day IS NOT NULL
               GROUP BY hour_of_day ORDER BY hour_of_day"""
        ).fetchall()

        # Mood distribution
        by_mood = conn.execute(
            """SELECT mood_state, COUNT(*) as cnt FROM play_events
               WHERE mood_state IS NOT NULL
               GROUP BY mood_state ORDER BY cnt DESC"""
        ).fetchall()

        # Average completion rate
        avg_comp = conn.execute(
            "SELECT AVG(avg_completion) as avg FROM songs WHERE avg_completion > 0"
        ).fetchone()["avg"] or 0

        # Most completed song
        most_completed = conn.execute(
            "SELECT title, artist, avg_completion FROM songs WHERE avg_completion > 0 ORDER BY avg_completion DESC LIMIT 1"
        ).fetchone()

        # Weekly trend (last 7 days)
        weekly = conn.execute(
            """SELECT DATE(played_at) as day, COUNT(*) as cnt FROM play_events
               WHERE played_at >= DATE('now', '-6 days')
               GROUP BY day ORDER BY day"""
        ).fetchall()
        # Fill in missing days
        from datetime import date as _date, timedelta
        today = _date.today()
        day_map = {r["day"]: r["cnt"] for r in weekly}
        weekly_plays = []
        for i in range(6, -1, -1):
            d = (today - timedelta(days=i)).isoformat()
            weekly_plays.append({"date": d, "count": day_map.get(d, 0)})

        # Energy distribution
        energy_buckets = conn.execute(
            """SELECT CASE
                 WHEN energy >= 0.66 THEN 'high'
                 WHEN energy >= 0.33 THEN 'mid'
                 ELSE 'low' END as bucket,
               COUNT(*) as cnt FROM songs WHERE play_count > 0
               GROUP BY bucket"""
        ).fetchall()
        bucket_map = {"low": 0, "mid": 0, "high": 0}
        for b in energy_buckets:
            bucket_map[b["bucket"]] = b["cnt"]
        total_buckets = max(sum(bucket_map.values()), 1)

        # Cluster distribution
        cluster_dist = conn.execute(
            """SELECT s.cluster_id, COUNT(*) as cnt FROM play_events pe
               JOIN songs s ON pe.song_id = s.id
               WHERE s.cluster_id >= 0
               GROUP BY s.cluster_id ORDER BY cnt DESC LIMIT 8"""
        ).fetchall()

        # Top genres from songs with most plays
        genres_raw = conn.execute(
            """SELECT s.genre_tags, COUNT(*) as play_cnt FROM play_events pe
               JOIN songs s ON pe.song_id = s.id
               WHERE s.genre_tags IS NOT NULL AND pe.signal != 'playing'
               GROUP BY pe.song_id ORDER BY play_cnt DESC LIMIT 20"""
        ).fetchall()
        genre_counter = {}
        for g in genres_raw:
            try:
                tags = json.loads(g["genre_tags"])
                for t in tags:
                    genre_counter[t] = genre_counter.get(t, 0) + 1
            except (json.JSONDecodeError, TypeError):
                pass
        top_genres = sorted(genre_counter.items(), key=lambda x: -x[1])[:6]
        total_genre_plays = max(sum(genre_counter.values()), 1)

        return {
            "total_plays": total_plays,
            "completed": completed,
            "skipped": skipped,
            "hearted": hearted,
            "replayed": replayed,
            "unique_songs_played": unique_songs,
            "total_songs_in_library": total_songs,
            "total_listen_secs": round(total_listen_secs),
            "completion_rate": round(completed / max(1, total_plays), 3),
            "skip_rate": round(skipped / max(1, total_plays), 3),
            "avg_completion_rate": round(avg_comp, 1),
            "session_count": session_count,
            "avg_songs_per_session": songs_per_session,
            "top_artists": [{"artist": r["artist"], "plays": r["cnt"]} for r in top_artists],
            "top_songs": [{"artist": r["artist"], "title": r["title"], "plays": r["cnt"]} for r in top_songs],
            "by_hour": [{"hour": r["hour_of_day"], "count": r["cnt"]} for r in by_hour],
            "by_mood": [{"mood": r["mood_state"], "count": r["cnt"]} for r in by_mood],
            "weekly_plays": weekly_plays,
            "energy_distribution": [
                {"bucket": "low", "count": bucket_map["low"], "pct": round(bucket_map["low"] / total_buckets * 100)},
                {"bucket": "mid", "count": bucket_map["mid"], "pct": round(bucket_map["mid"] / total_buckets * 100)},
                {"bucket": "high", "count": bucket_map["high"], "pct": round(bucket_map["high"] / total_buckets * 100)},
            ],
            "cluster_distribution": [
                {"cluster_id": r["cluster_id"], "count": r["cnt"]} for r in cluster_dist
            ],
            "top_genres": [{"genre": g, "pct": round(c / total_genre_plays * 100)} for g, c in top_genres],
            "most_completed": {
                "title": most_completed["title"] if most_completed else None,
                "artist": most_completed["artist"] if most_completed else None,
                "avg_completion": round(most_completed["avg_completion"], 1) if most_completed else 0,
            },
        }
    finally:
        conn.close()


@app.get("/api/stats/daily-report")
def daily_report():
    """Today's listening summary."""
    from datetime import date as _date
    today = _date.today().isoformat()
    conn = database.get_connection()
    try:
        events = conn.execute(
            """SELECT pe.*, s.artist, s.title, s.duration_secs, s.energy FROM play_events pe
               LEFT JOIN songs s ON pe.song_id = s.id
               WHERE DATE(pe.played_at) = ?
               ORDER BY pe.played_at""",
            (today,),
        ).fetchall()
        if not events:
            return {"date": today, "total_songs": 0, "message": "No listening today yet."}

        total = len(events)
        completed = sum(1 for e in events if e["signal"] == "completed")
        skipped = sum(1 for e in events if e["signal"] in ("skip_early", "skip_late"))
        hearted = sum(1 for e in events if e["signal"] == "hearted")
        replayed = sum(1 for e in events if e["signal"] == "replayed")

        # Listening time (prorated by completion_pct)
        listen_secs = sum(
            (e["duration_secs"] or 0) * (e["completion_pct"] or 0) / 100.0
            for e in events if e["signal"] in ("completed", "skip_early", "skip_late")
        )

        # Unique songs
        unique = len(set(e["song_id"] for e in events if e["song_id"]))

        # Top artists today
        artist_counts = {}
        for e in events:
            a = e["artist"]
            if a:
                artist_counts[a] = artist_counts.get(a, 0) + 1
        top_artists = sorted(artist_counts.items(), key=lambda x: -x[1])[:5]

        # Top songs today
        song_counts = {}
        for e in events:
            sid = e["song_id"]
            if sid and e["artist"] and e["title"]:
                key = (e["artist"], e["title"])
                song_counts[key] = song_counts.get(key, 0) + 1
        top_songs = sorted(song_counts.items(), key=lambda x: -x[1])[:5]

        # Mood distribution
        mood_counts = {}
        for e in events:
            m = e["mood_state"]
            if m:
                mood_counts[m] = mood_counts.get(m, 0) + 1

        # Avg energy today
        energies = [e["energy"] for e in events if e["energy"] is not None]
        energy_avg = round(sum(energies) / max(len(energies), 1), 2)

        # Session count today
        session_ids = set(e["session_id"] for e in events if e["session_id"])
        session_count = len(session_ids)

        return {
            "date": today,
            "total_songs": total,
            "unique_songs": unique,
            "completed": completed,
            "skipped": skipped,
            "hearted": hearted,
            "replayed": replayed,
            "listen_minutes": round(listen_secs / 60, 1),
            "completion_rate": round(completed / max(1, total), 3),
            "energy_avg": energy_avg,
            "session_count": session_count,
            "top_artists": [{"artist": a, "plays": c} for a, c in top_artists],
            "top_songs": [{"artist": a, "title": t, "plays": c} for (a, t), c in top_songs],
            "mood_distribution": mood_counts,
        }
    finally:
        conn.close()


@app.get("/api/energy/trajectory")
def energy_trajectory():
    """Get current energy trajectory state."""
    traj = player_engine.get_player().context.energy
    return {
        "direction": traj.get_direction(),
        "current_energy": traj.get_current_energy(),
        "recent_energies": [e["energy"] for e in traj._recent_energies],
    }


@app.get("/api/mood/history")
def mood_history():
    """Get mood change history for the current session."""
    if not _history_session_id():
        return {"mood_changes": []}
    conn = database.get_connection()
    try:
        row = conn.execute("SELECT mood_changes FROM sessions WHERE id = ?", (_history_session_id(),)).fetchone()
        if row and row["mood_changes"]:
            import json as _json
            return {"mood_changes": _json.loads(row["mood_changes"])}
        return {"mood_changes": []}
    finally:
        conn.close()


@app.get("/api/mood/centroid")
def get_mood_centroid(mood: str):
    """Get the audio embedding centroid for a mood (computed from completed plays).

    Returns the centroid vector and availability status.
    The centroid is the average MuQ-MuLan audio embedding of songs completed
    in the given mood, representing the user's personal "sound" for that mood.
    """
    msm = _get_mood_state_machine()
    centroid = msm.get_mood_centroid(mood)
    if centroid is None:
        return {"centroid": None, "available": False}
    return {"centroid": centroid, "available": True}


@app.get("/api/songs/{song_id:int}/similar")
def similar_songs(song_id: int, limit: int = 10, source: str = "auto"):
    """Find songs similar to a given song using ChromaDB embedding search.

    source param:
      - "auto" (default): prefer audio embeddings if available, fall back to text
      - "audio": force MuQ-MuLan audio embeddings (musical similarity)
      - "text": force text embeddings (metadata/description similarity)
    """
    from engine.retriever import get_chroma_collection

    # Determine which collection to use
    use_audio = False
    if source in ("auto", "audio") and config.MUQ_ENABLED:
        try:
            audio_collection = get_chroma_collection(config.MUQ_AUDIO_COLLECTION)
            audio_check = audio_collection.get(ids=[str(song_id)], include=["embeddings"])
            if audio_check.get("embeddings") is not None and len(audio_check["embeddings"]) > 0 and audio_check["embeddings"][0] is not None:
                use_audio = True
        except Exception:
            pass

    if use_audio:
        collection = get_chroma_collection(config.MUQ_AUDIO_COLLECTION)
    else:
        collection = get_chroma_collection("songs")

    try:
        results = collection.get(
            ids=[str(song_id)],
            include=["embeddings"],
        )
        if results.get("embeddings") is None or len(results["embeddings"]) == 0 or results["embeddings"][0] is None:
            # Fallback to the other collection
            fallback = get_chroma_collection("songs") if use_audio else None
            if fallback:
                results = fallback.get(ids=[str(song_id)], include=["embeddings"])
                collection = fallback
        if results.get("embeddings") is None or len(results["embeddings"]) == 0 or results["embeddings"][0] is None:
                return {"error": "Song has no embedding"}
        embedding = results["embeddings"][0]

        similar = collection.query(
            query_embeddings=[embedding],
            n_results=limit + 1,
            include=["distances", "metadatas"],
        )

        songs = []
        for i in range(len(similar["ids"][0])):
            sid = int(similar["ids"][0][i])
            if sid == song_id:
                continue
            meta = similar["metadatas"][0][i]
            dist = similar["distances"][0][i]
            score = 1.0 - dist
            song = database.get_song(sid)
            if song:
                songs.append({
                    "song_id": sid,
                    "score": round(score, 4),
                    "artist": song.get("artist", ""),
                    "title": song.get("title", ""),
                    "energy": float(meta.get("energy", 0.5)),
                    "valence": float(meta.get("valence", 0.5)),
                    "source": "audio" if use_audio else "text",
                })
            if len(songs) >= limit:
                break
        return songs
    except Exception as e:
        return {"error": str(e)}


class MusicSearchRequest(BaseModel):
    text: str
    limit: int = 10


@app.post("/api/search/music")
def search_music(req: MusicSearchRequest):
    """Search for songs by text description using MuQ-MuLan cross-modal embeddings.

    Embeds the text query with MuQ-MuLan's text encoder, then queries
    the audio embedding collection for musically similar songs.
    """
    if not config.MUQ_ENABLED:
        return {"error": "MuQ is disabled (set MUQ_ENABLED=true)"}

    try:
        from llm.muq_engine import is_available, embed_texts
        if not is_available():
            return {"error": "MuQ-MuLan not available (install torch + muq)"}
    except Exception as e:
        return {"error": f"MuQ check failed: {e}"}

    try:
        # Embed the text query
        text_embeds = embed_texts([req.text])
        if not text_embeds:
            return {"error": "Failed to embed text query"}
        query_vector = text_embeds[0]

        # Query audio collection
        from engine.retriever import get_chroma_collection
        audio_collection = get_chroma_collection(config.MUQ_AUDIO_COLLECTION)
        results = audio_collection.query(
            query_embeddings=[query_vector],
            n_results=req.limit,
            include=["distances", "metadatas"],
        )

        songs = []
        for i in range(len(results["ids"][0])):
            sid = int(results["ids"][0][i])
            meta = results["metadatas"][0][i]
            dist = results["distances"][0][i]
            score = 1.0 - dist
            song = database.get_song(sid)
            if song:
                songs.append({
                    "song_id": sid,
                    "score": round(score, 4),
                    "artist": song.get("artist", ""),
                    "title": song.get("title", ""),
                    "energy": float(meta.get("energy", 0.5)),
                    "valence": float(meta.get("valence", 0.5)),
                })
        return songs
    except Exception as e:
        return {"error": str(e)}


# ============================================================
# Folder Filter Endpoints
# ============================================================

class FolderFilterRequest(BaseModel):
    folders: list[str]


class RecommendationFiltersRequest(BaseModel):
    folders: list[str] = []
    mtime_min_days: int | None = None
    mtime_max_days: int | None = None
    artist_mode: str | None = None
    artists: list[str] = []


@app.get("/api/songs/subfolders")
def list_subfolders():
    """List all unique subfolders with song counts."""
    import math
    subfolders = database.get_subfolders()
    counts = database.get_subfolder_song_counts()
    total = database.get_total_song_count()
    return {
        "subfolders": [{"name": f, "count": counts.get(f, 0)} for f in subfolders],
        "total_songs": total,
    }


@app.get("/api/songs/folder-ticks")
def folder_ticks():
    """Get per-folder avg mtime data for tick marks on the recency slider."""
    import math
    import time as _time
    now_ts = _time.time()
    conn = database.get_connection()
    try:
        rows = conn.execute(
            """SELECT subfolder, AVG(file_mtime) as avg_mtime, COUNT(*) as cnt,
                      date(MIN(file_mtime), 'unixepoch') as earliest_date
               FROM songs
               WHERE file_mtime IS NOT NULL AND subfolder IS NOT NULL AND subfolder != ''
               GROUP BY subfolder
               ORDER BY subfolder"""
        ).fetchall()
    finally:
        conn.close()

    ticks = []
    max_days_ago = 0
    min_days_ago = float("inf")
    for r in rows:
        avg = r["avg_mtime"]
        if avg is None:
            continue
        days_ago = (now_ts - avg) / 86400.0
        ticks.append({
            "folder": r["subfolder"],
            "avg_mtime": round(avg),
            "days_ago": round(days_ago, 1),
            "song_count": r["cnt"],
            "earliest_date": r["earliest_date"] or "",
        })
        if days_ago > max_days_ago:
            max_days_ago = days_ago
        if days_ago < min_days_ago:
            min_days_ago = days_ago

    slider_max = max(1825, math.ceil(max_days_ago / 100) * 100)
    slider_max = min(3650, slider_max)

    return {
        "ticks": ticks,
        "min_days_ago": round(min_days_ago, 1) if min_days_ago != float("inf") else 0,
        "max_days_ago": round(max_days_ago, 1) if max_days_ago > 0 else 1825,
        "slider_max_days": slider_max,
    }


@app.get("/api/filter/folder")
def get_folder_filter():
    """Get the current folder filter (proxy to recommendation_filters.folders)."""
    data = _get_recommendation_filters()
    return {"folders": data.get("folders", [])}


@app.post("/api/filter/folder")
def set_folder_filter(req: FolderFilterRequest):
    """Set folder filter (shim: updates recommendation_filters.folders).

    Body: {"folders": ["song 40", "song 41", "song 42"]}
    """
    data = _get_recommendation_filters()
    data["folders"] = req.folders
    _session_database().set_setting("recommendation_filters", json.dumps(data))
    _trigger_rebuild()
    broadcast("recommendation_filters_changed", data)
    return {"status": "set", "folders": req.folders}


@app.post("/api/filter/folder/clear")
def clear_folder_filter():
    """Clear folder filter (shim: updates recommendation_filters.folders)."""
    data = _get_recommendation_filters()
    data["folders"] = []
    _session_database().set_setting("recommendation_filters", json.dumps(data))
    _trigger_rebuild()
    broadcast("recommendation_filters_changed", data)
    return {"status": "cleared"}


# ── Recommendation Filters ──────────────────────────────


def _get_recommendation_filters() -> dict:
    """Parse the recommendation_filters setting into a dict."""
    raw = _session_database().get_setting("recommendation_filters") or ""
    if raw and raw.strip():
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            pass
    return {
        "folders": [],
        "mtime_min_days": None,
        "mtime_max_days": None,
        "artist_mode": None,
        "artists": [],
    }


def _trigger_rebuild():
    """Helper: trigger a queue rebuild + broadcast."""
    qm = _get_queue_manager()
    p = player_engine.get_player()
    current_song_id = p.get_current_song_id()
    session_id = _history_session_id()
    qm.request_rebuild()


@app.get("/api/filter/recommendation")
def get_recommendation_filters():
    """Get all active recommendation filters."""
    return _get_recommendation_filters()


@app.post("/api/filter/recommendation")
def set_recommendation_filters(req: RecommendationFiltersRequest):
    """Set recommendation filters (folder, mtime range, artist mode)."""
    data = req.model_dump()
    _session_database().set_setting("recommendation_filters", json.dumps(data))
    _trigger_rebuild()
    broadcast("recommendation_filters_changed", data)
    return {"status": "set", "filters": data}


@app.post("/api/filter/recommendation/clear")
def clear_recommendation_filters():
    """Clear all recommendation filters."""
    default = {
        "folders": [],
        "mtime_min_days": None,
        "mtime_max_days": None,
        "artist_mode": None,
        "artists": [],
    }
    _session_database().set_setting("recommendation_filters", json.dumps(default))
    _trigger_rebuild()
    broadcast("recommendation_filters_changed", default)
    return {"status": "cleared"}


# ============================================================
# Settings Endpoints
# ============================================================

@app.get("/api/settings")
def get_settings():
    settings = database.get_all_settings()
    from engine.session_settings import SESSION_SETTING_KEYS
    db = _session_database()
    settings.update({key: db.get_setting(key) for key in SESSION_SETTING_KEYS})
    settings['llm_reranking_default_enabled'] = database.get_setting('llm_reranking_enabled') or 'true'
    return settings


_SETTING_KEY_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_SETTING_MAX_LENGTH = 20000  # the largest real values are small JSON blobs (hotkeys, filters)
# Numeric settings whose range the engine relies on. Others stay free-form text.
_SETTING_RANGES = {"exploration_level": (0.0, 1.0), "jitter_strength": (0.0, 1.0)}


def _validated_setting(key, value):
    """Return the text to store for a setting, or raise ValueError saying why not."""
    if not isinstance(key, str) or not _SETTING_KEY_RE.fullmatch(key):
        raise ValueError("Setting names use lowercase letters, digits and underscores")
    if isinstance(value, bool):
        text = "true" if value else "false"
    elif value is None:
        text = ""
    elif isinstance(value, (str, int, float)):
        text = str(value)
    else:
        raise ValueError(f"Setting '{key}' must be text, a number or true/false")
    if len(text) > _SETTING_MAX_LENGTH:
        raise ValueError(f"Setting '{key}' is too long")
    if key in _SETTING_RANGES:
        low, high = _SETTING_RANGES[key]
        try:
            number = float(text)
        except ValueError:
            number = math.nan
        if not (math.isfinite(number) and low <= number <= high):
            raise ValueError(f"Setting '{key}' must be a number from {low:g} to {high:g}")
    return text


@app.put("/api/settings/{key}")
def update_setting(key: str, body: dict):
    try:
        value = _validated_setting(key, body.get("value", ""))
    except ValueError as invalid:
        raise HTTPException(422, str(invalid))
    if key == 'llm_reranking_enabled':
        if type(value) is bool:
            enabled = value
        elif value in ('true', 'false'):
            enabled = value == 'true'
        else:
            raise HTTPException(422, 'Reranking enabled must be true or false')
        scope = body.get('scope', 'session')
        if scope == 'global':
            database.set_setting(key, str(enabled).lower())
        elif scope == 'session':
            _get_queue_manager().set_reranking_enabled(enabled)
        else:
            raise HTTPException(422, 'Setting scope must be session or global')
        return {'status': 'updated', 'key': key, 'value': str(enabled).lower(), 'scope': scope}
    _session_database().set_setting(key, value)
    # Hot-reload provider settings
    if key in ("chat_provider", "embed_provider"):
        try:
            from llm import reset_providers
            reset_providers()
        except Exception as e:
            print(f"[llm] Provider reset failed: {e}")
    return {"status": "updated", "key": key, "value": value}


@app.post("/api/settings/reset-recommendations")
def reset_recommendations():
    """Reset all recommendation data: play events, transitions, song stats, and settings."""
    from engine import energy as energy_engine
    qm = _get_queue_manager()
    conn = database.get_connection()
    try:
        conn.execute("DELETE FROM play_events")
        conn.execute("DELETE FROM transitions")
        conn.execute("""UPDATE songs SET
            play_count = 0, skip_count = 0, complete_count = 0,
            replay_count = 0, avg_completion = 0.0, recovery_score = 0.5,
            last_played = NULL""")
        conn.commit()
    finally:
        conn.close()

    _session_database().set_setting("exploration_level", "0.3")
    _session_database().set_setting("genre_filter", "")
    _session_database().set_setting("artist_filter", "")
    database.set_setting("vibe_lock_active", "false")
    database.set_setting("vibe_lock_song_id", None)
    database.set_setting("vibe_lock_expires", None)
    database.set_setting("onboarding_complete", "false")

    qm._recently_recommended_ids = set()
    qm._skip_streak = 0
    qm.clear_queue()
    traj = player_engine.get_player().context.energy
    traj._recent_energies = []
    _get_mood_state_machine().deactivate_vibe_lock()

    logger.info("Recommendations reset by user")
    return {"status": "reset", "message": "Recommendations reset. Restart to re-seed your taste."}


@app.get("/api/settings/export")
def export_settings():
    """Export all settings, collections, and custom song metadata as JSON."""
    settings = database.get_all_settings()
    collections = database.get_collections_with_songs()
    metadata = database.get_user_modified_songs()

    return {
        "exported_at": datetime.now().isoformat(),
        "version": "2.4.1",
        "settings": settings,
        "collections": [
            {
                "name": c["name"],
                "description": c.get("description", ""),
                "song_ids": c.get("song_ids", []),
            }
            for c in collections
        ],
        "song_metadata": {
            str(s["id"]): {
                "user_tags": s.get("user_tags"),
                "user_notes": s.get("user_notes"),
                "dj_effect_eligible": s.get("dj_effect_eligible"),
            }
            for s in metadata
        },
    }


@app.post("/api/settings/import")
def import_settings(body: dict):
    """Import settings from JSON export. Merges with existing data.

    The file is untrusted input: entries that are malformed or out of range
    are skipped (and reported) rather than written.
    """
    data = body.get("data", body)
    if not isinstance(data, dict):
        raise HTTPException(422, "Settings import must be a JSON object")
    imported_settings = 0
    imported_collections = 0
    imported_metadata = 0
    skipped_settings = []

    settings = data.get("settings")
    if isinstance(settings, dict):
        for key, value in settings.items():
            try:
                database.set_setting(key, _validated_setting(key, value))
            except ValueError:
                skipped_settings.append(str(key))
                continue
            imported_settings += 1

    collections = data.get("collections")
    if isinstance(collections, list):
        for col in collections:
            if not isinstance(col, dict):
                continue
            name = col.get("name")
            if not isinstance(name, str) or not name.strip():
                name = "Imported"
            if database.get_collection_by_name(name):
                continue
            description = col.get("description")
            col_id = database.create_collection(name, description if isinstance(description, str) else "")
            song_ids = col.get("song_ids")
            position = 0
            for song_id in song_ids if isinstance(song_ids, list) else []:
                # Song ids from another library may not exist here.
                if type(song_id) is not int or not database.get_song(song_id):
                    continue
                database.add_to_collection(col_id, song_id, position=position)
                position += 1
            imported_collections += 1

    song_metadata = data.get("song_metadata")
    if isinstance(song_metadata, dict):
        for song_id_str, meta in song_metadata.items():
            try:
                song_id = int(song_id_str)
            except (ValueError, TypeError):
                continue
            if not isinstance(meta, dict) or not database.get_song(song_id):
                continue
            updates = {}
            if isinstance(meta.get("user_tags"), str):
                updates["user_tags"] = meta["user_tags"]
            if isinstance(meta.get("user_notes"), str):
                updates["user_notes"] = meta["user_notes"]
            if meta.get("dj_effect_eligible") in (0, 1, True, False, "0", "1"):
                updates["dj_effect_eligible"] = int(meta["dj_effect_eligible"])
            if updates:
                database.update_song(song_id, **updates)
                imported_metadata += 1

    logger.info("Settings import: %d settings (%d skipped), %d collections, %d song metadata",
                imported_settings, len(skipped_settings), imported_collections, imported_metadata)
    return {
        "status": "imported",
        "settings_count": imported_settings,
        "skipped_settings": skipped_settings,
        "collections_count": imported_collections,
        "song_metadata_count": imported_metadata,
    }


@app.post("/api/settings/wipe-db")
def wipe_database():
    """Wipe the database and embeddings, then clear caches. Requires restart.

    All or nothing, and recoverable: the SQLite files and the Chroma folder are
    renamed into a timestamped backup folder under the data directory. A rename
    either happens completely or not at all, and if any of them fails the
    earlier ones are undone, so a failed wipe leaves the library as it was.
    Regenerable caches (art, speech) are deleted only after that succeeds.
    """
    import shutil
    from db.chroma import release_chroma_client

    backup_dir = os.path.join(config.DATA_DIR, "wiped-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
    # Chroma first: it is the store most likely to be held open.
    targets = [config.CHROMA_PATH, config.DB_PATH, config.DB_PATH + "-wal", config.DB_PATH + "-shm"]
    moved = []
    try:
        # A running Chroma keeps its files open, which blocks the move on Windows.
        release_chroma_client()
        os.makedirs(backup_dir, exist_ok=True)
        for source in targets:
            if os.path.exists(source):
                destination = os.path.join(backup_dir, os.path.basename(source))
                os.rename(source, destination)
                moved.append((source, destination))
    except Exception as e:
        restored = True
        for source, destination in reversed(moved):
            try:
                os.rename(destination, source)
            except OSError as undo_error:
                restored = False
                logger.error("Could not restore %s from %s: %s", source, destination, undo_error)
        if restored:
            try:
                os.rmdir(backup_dir)
            except OSError:
                pass
        logger.error("Database wipe failed: %s", e)
        raise HTTPException(
            status_code=409,
            detail=(f"Wipe failed and nothing was removed: {e}. Stop playback and ingest, then try again."
                    if restored else
                    f"Wipe failed part-way: {e}. The moved files are in {backup_dir}."))

    for cache_dir in (config.ART_DIR, config.TTS_CACHE_DIR):
        shutil.rmtree(cache_dir, ignore_errors=True)
    logger.info("Database wiped; previous data moved to %s", backup_dir)
    return {
        "status": "wiped",
        "backup": backup_dir,
        "message": f"Database wiped. The previous data was moved to {backup_dir}; "
                   "delete that folder once you are sure. Please restart the server.",
    }


@app.post("/api/taste/reseed")
def reseed_taste():
    """Reseed taste: clear immediate + session memory layers, keep long-term stats."""
    qm = _get_queue_manager()

    # Delete last 50 positive signals (immediate + session layers)
    conn = database.get_connection()
    try:
        conn.execute("""
            DELETE FROM play_events
            WHERE id IN (
                SELECT id FROM play_events
                WHERE signal IN ('hearted', 'replayed', 'completed', 'onboard_heart')
                ORDER BY played_at DESC
                LIMIT 50
            )
        """)
        conn.commit()
    finally:
        conn.close()

    # Reset queue state
    qm._recently_recommended_ids = set()
    qm._skip_streak = 0
    qm.clear_queue()
    _get_mood_state_machine().deactivate_vibe_lock()

    # Invalidate constellations (will rebuild on next queue)
    if hasattr(qm, '_constellations') and qm._constellations:
        qm._constellations.invalidate()

    # Trigger onboarding pick screen
    database.set_setting("onboarding_complete", "false")

    broadcast("taste_reseeded", {})
    return {"status": "reseeded", "message": "Taste reseeded. Pick 5 songs to re-calibrate."}


@app.get("/api/taste/constellations")
def get_constellations():
    """Return current taste constellation data."""
    qm = _get_queue_manager()
    if not hasattr(qm, '_constellations') or not qm._constellations:
        return {"active": False, "reason": "not_initialized"}
    return qm._constellations.get_constellation_summary()


@app.get("/api/taste/constellations/diagnostics")
def get_constellation_diagnostics():
    """Return detailed constellation health diagnostics.

    Includes per-pocket completion/skip/heart rates, silhouette score,
    mean pairwise similarity, etc.
    """
    qm = _get_queue_manager()
    if not hasattr(qm, '_constellations') or not qm._constellations:
        return {"active": False, "reason": "not_initialized"}
    return qm._constellations.get_diagnostics()


# ============================================================
# LLM Status
# ============================================================

@app.get("/api/llm/status")
def llm_status():
    """Return health status of all configured LLM providers."""
    result = {
        "chat": {"openai": None, "ollama": None},
        "embed": {"openai": None, "ollama": None},
        "active_chat": None,
        "active_embed": None,
    }

    # Determine which providers to check
    chat_provider = "auto"
    embed_provider = "auto"
    try:
        from db import database
        cp = database.get_setting("chat_provider")
        if cp:
            chat_provider = cp
        ep = database.get_setting("embed_provider")
        if ep:
            embed_provider = ep
    except Exception:
        pass
    if chat_provider not in ("openai", "ollama", "auto"):
        chat_provider = config.CHAT_PROVIDER or "auto"
    if embed_provider not in ("openai", "ollama", "auto"):
        embed_provider = config.EMBED_PROVIDER or "auto"

    def _check_chat_openai():
        try:
            from llm.openai_provider import OpenAIChatClient
            client = OpenAIChatClient()
            client.chat(None, [{"role": "user", "content": "hi"}], timeout=5)
            return {"healthy": True, "model": config.OPENAI_CHAT_MODEL}
        except Exception as e:
            return {"healthy": False, "error": str(e)[:200]}

    def _check_chat_ollama():
        try:
            from llm.ollama_provider import OllamaChatClient
            client = OllamaChatClient()
            client.chat(None, [{"role": "user", "content": "hi"}], timeout=5)
            return {"healthy": True, "model": config.OLLAMA_CHAT_MODEL}
        except Exception as e:
            return {"healthy": False, "error": str(e)[:200]}

    def _check_embed_openai():
        try:
            from llm.openai_provider import OpenAIEmbedClient
            client = OpenAIEmbedClient()
            client.embed(None, "test", timeout=5)
            return {"healthy": True, "model": config.OPENAI_EMBED_MODEL}
        except Exception as e:
            return {"healthy": False, "error": str(e)[:200]}

    def _check_embed_ollama():
        try:
            from llm.ollama_provider import OllamaEmbedClient
            client = OllamaEmbedClient()
            client.embed(None, "test", timeout=5)
            return {"healthy": True, "model": config.OLLAMA_EMBED_MODEL}
        except Exception as e:
            return {"healthy": False, "error": str(e)[:200]}

    # Chat providers
    if chat_provider in ("openai", "auto"):
        result["chat"]["openai"] = _check_chat_openai()
    if chat_provider in ("ollama", "auto"):
        result["chat"]["ollama"] = _check_chat_ollama()

    # Embed providers
    if embed_provider in ("openai", "auto"):
        result["embed"]["openai"] = _check_embed_openai()
    if embed_provider in ("ollama", "auto"):
        result["embed"]["ollama"] = _check_embed_ollama()

    # Determine active provider (first healthy one)
    if chat_provider == "openai" and result["chat"]["openai"]:
        if result["chat"]["openai"].get("healthy"):
            result["active_chat"] = "openai"
    elif chat_provider == "ollama" and result["chat"]["ollama"]:
        if result["chat"]["ollama"].get("healthy"):
            result["active_chat"] = "ollama"
    elif chat_provider == "auto":
        if result["chat"]["openai"] and result["chat"]["openai"].get("healthy"):
            result["active_chat"] = "openai"
        elif result["chat"]["ollama"] and result["chat"]["ollama"].get("healthy"):
            result["active_chat"] = "ollama"

    if embed_provider == "openai" and result["embed"]["openai"]:
        if result["embed"]["openai"].get("healthy"):
            result["active_embed"] = "openai"
    elif embed_provider == "ollama" and result["embed"]["ollama"]:
        if result["embed"]["ollama"].get("healthy"):
            result["active_embed"] = "ollama"
    elif embed_provider == "auto":
        if result["embed"]["openai"] and result["embed"]["openai"].get("healthy"):
            result["active_embed"] = "openai"
        elif result["embed"]["ollama"] and result["embed"]["ollama"].get("healthy"):
            result["active_embed"] = "ollama"

    return result


# ============================================================
# Process Manager Endpoints
# ============================================================


@app.get("/api/processes")
def list_processes():
    """List all managed processes and their current status."""
    pm = get_process_manager()
    return {"processes": pm.get_all_statuses()}


class ProcessActionRequest(BaseModel):
    name: str


@app.post("/api/processes/start")
def start_process(req: ProcessActionRequest):
    """Start a managed process by name. Idempotent — no-op if already running."""
    pm = get_process_manager()
    proc = pm.get(req.name)
    if not proc:
        return {"status": "error", "error": f"Unknown process '{req.name}'"}
    ok = pm.start(req.name)
    status = pm.get_status(req.name)
    if ok:
        return {"status": "started" if status["state"] == "running" else "starting", **status}
    return {"status": "failed", **status}


@app.post("/api/processes/stop")
def stop_process(req: ProcessActionRequest):
    """Stop a managed process by name. Idempotent — no-op if already stopped."""
    pm = get_process_manager()
    proc = pm.get(req.name)
    if not proc:
        return {"status": "error", "error": f"Unknown process '{req.name}'"}
    pm.stop(req.name)
    return {"status": "stopped", **pm.get_status(req.name)}


@app.get("/api/processes/{name}/logs")
def process_logs(name: str, tail: int = 100):
    """Return recent log output for a managed process."""
    pm = get_process_manager()
    proc = pm.get(name)
    if not proc:
        return {"status": "error", "error": f"Unknown process '{name}'"}
    return {"name": name, "logs": pm.get_logs(name, tail=tail)}


# ============================================================
# Mode Toggle
# ============================================================

class ModeToggleRequest(BaseModel):
    mode: str


@app.post("/api/mode/toggle")
def toggle_mode(req: ModeToggleRequest):
    """Switch between radio and normal mode."""
    if req.mode not in ("radio", "normal"):
        return {"error": "Invalid mode. Must be 'radio' or 'normal'"}
    _session_database().set_setting("current_mode", req.mode)
    # Clear queue when switching modes
    qm = _get_queue_manager()
    with qm._condition:
        qm._queue.clear()
    return {"status": "toggled", "mode": req.mode}


# ============================================================
# Recommendation Endpoint
# ============================================================

@app.get("/api/recommend")
def get_recommendation():
    """Preview the next ranked song without consuming queue or listening history."""
    qm = _get_queue_manager()
    for item in qm._get_display_queue():
        if item.get('song_id') and item.get('type') != 'talk_segment':
            return {key: item.get(key) for key in ('song_id', 'slot', 'reason')}
    qm.request_rebuild()
    return {'pending': True, 'queue': []}


# ============================================================
# Archetype Endpoint
# ============================================================

@app.get("/api/archetype")
def get_archetype():
    """Return detected listener archetype."""
    archetype_name, metrics = archetype_engine.detect_archetype()
    return {
        "archetype": archetype_name,
        "description": {
            "explorer": "Loves discovering new music",
            "comfort_listener": "Prefers familiar favorites",
            "deep_listener": "Listens to songs all the way through",
            "mood_listener": "Chooses music based on mood",
        }.get(archetype_name, "Music enthusiast"),
        "metrics": metrics,
    }


# ============================================================
# Announcement Endpoint
# ============================================================

_async_announcement_text = None
_async_announcement_time = 0


def _generate_announcement_background():
    """Generate announcement in background thread."""
    global _async_announcement_text, _async_announcement_time
    try:
        from announcer import get_announcement, AnnounceTrigger
        p = player_engine.get_player()
        qm = _get_queue_manager()
        msm = _get_mood_state_machine()

        current_song_id = p.get_current_song_id()
        current_song = database.get_song(current_song_id) if current_song_id else None
        next_song = None
        next_song_id = None
        with qm._condition:
            if qm._queue:
                next_song_id = qm._queue[0].get("song_id")
        if next_song_id:
            next_song = database.get_song(next_song_id)

        context = {
            "current_song": dict(current_song) if current_song else {},
            "next_song": dict(next_song) if next_song else {},
            "mood_state": msm.get_state(),
            "skip_streak": qm._skip_streak,
            "hour": datetime.now().hour,
        }

        text = get_announcement(context, AnnounceTrigger.RADIO_INTRO)
        if text:
            _async_announcement_text = text
            _async_announcement_time = time.time()
    except Exception as e:
        print(f"Background announcement failed: {e}")


@app.get("/api/announcement/next")
def get_next_announcement():
    """Return next scheduled announcement text (quick fallback + background async generation)."""
    global _async_announcement_text, _async_announcement_time

    # Return cached async announcement if available and recent (< 30s)
    if _async_announcement_text and (time.time() - _async_announcement_time) < 30:
        return {"text": _async_announcement_text}

    # Quick fallback: generate a simple announcement immediately
    p = player_engine.get_player()
    qm = _get_queue_manager()
    current_song_id = p.get_current_song_id()
    current_song = database.get_song(current_song_id) if current_song_id else None

    next_song = None
    next_song_id = None
    with qm._condition:
        if qm._queue:
            next_song_id = qm._queue[0].get("song_id")
    if next_song_id:
        next_song = database.get_song(next_song_id)

    artist = next_song.get("artist", "the artist") if next_song else "the artist"
    title = next_song.get("title", "a track") if next_song else "a track"
    fallback = f"Next up, {artist} - {title}."

    # Start background generation of a better announcement
    threading.Thread(target=_generate_announcement_background, daemon=True).start()

    return {"text": fallback}


# ============================================================
# TTS Status
# ============================================================

@app.get("/api/tts/status")
def tts_status():
    """Return TTS and voice engine status."""
    qm = _get_queue_manager()
    p = player_engine.get_player()
    next_song_id = None
    next_is_talk = False
    with qm._condition:
        next_is_talk = len(qm._pending_talk_segments) > 0
        if qm._queue:
            first = qm._queue[0]
            next_song_id = first.get("song_id")

    ready = False
    if next_song_id:
        with qm._pregen_lock:
            cached = qm._pregen_cache.get(next_song_id)
            ready = bool(cached and cached.get("wav_path") and not cached.get("no_announcement"))

    # Voice manager status
    try:
        from announcer.voice_manager import get_voice_manager
        vm_status = get_voice_manager().get_status()
    except Exception:
        vm_status = {"active_engine": "piper", "active_voice": ""}

    return {
        "next_song_ready": ready,
        "next_is_talk_segment": next_is_talk,
        "pregen_cache_size": len(qm._pregen_cache),
        "tts_enabled": config.TTS_ENABLED,
        "talk_segments_enabled": (database.get_setting("talk_segments_enabled") or "false").lower() == "true",
        "voice_engine": vm_status.get("active_engine"),
        "active_voice": vm_status.get("active_voice"),
        "voice_mode": vm_status.get("voice_mode", "user_select"),
        "gpu_available": vm_status.get("gpu_available"),
        "omnivoice_ready": vm_status.get("omnivoice_ready", False),
        "all_voices": vm_status.get("all_voices", {}),
    }


# ============================================================
# Radio Talk Show Endpoints
# ============================================================

from announcer.speech_direction import SETTING_DEFAULTS as SPEECH_SETTING_DEFAULTS


@app.get("/api/talk/config")
def get_talk_config():
    """Get all talk show settings."""
    settings = _session_database()
    return {
        "talk_segments_enabled": settings.get_setting("talk_segments_enabled") or "false",
        "talk_caller_enabled": settings.get_setting("talk_caller_enabled") or "true",
        "talk_caller_mode": settings.get_setting("talk_caller_mode") or "influences_queue",
        "talk_monologue_enabled": settings.get_setting("talk_monologue_enabled") or "true",
        "talk_guest_takeover_enabled": settings.get_setting("talk_guest_takeover_enabled") or "true",
        "talk_frequency": settings.get_setting("talk_frequency") or "4",
        "talk_guest_songs_per_set": settings.get_setting("talk_guest_songs_per_set") or "4",
        "talk_segment_cooldown": settings.get_setting("talk_segment_cooldown") or "2",
        "talk_caller_heartbroken_enabled": settings.get_setting("talk_caller_heartbroken_enabled") or "false",
        "talk_caller_melancholy_enabled": settings.get_setting("talk_caller_melancholy_enabled") or "false",
        "talk_volume": settings.get_setting("talk_volume") or "100",
        **{key: settings.get_setting(key) or default for key, default in SPEECH_SETTING_DEFAULTS.items()},
    }


@app.post("/api/talk/config")
def update_talk_config(body: dict):
    """Update talk show settings in bulk."""
    settings = _session_database()
    allowed = {
        "talk_segments_enabled", "talk_caller_enabled", "talk_caller_mode",
        "talk_monologue_enabled", "talk_guest_takeover_enabled",
        "talk_frequency", "talk_guest_songs_per_set", "talk_segment_cooldown",
        "talk_caller_heartbroken_enabled", "talk_caller_melancholy_enabled",
        "talk_volume", *SPEECH_SETTING_DEFAULTS,
    }
    for key, value in body.items():
        if key in allowed:
            settings.set_setting(key, str(value))
            if key == "talk_segments_enabled" and str(value).lower() != "true":
                player_engine.get_player().context.talk.reset_talk_counters()
    return {"status": "updated"}


@app.get("/api/talk/voice-status")
def talk_voice_status():
    """Check which TTS voices are available across all engines."""
    from announcer.voice_manager import get_voice_manager
    vm = get_voice_manager()
    status = vm.get_status()
    all_voices = status.get("all_voices", {})

    # Build per-engine voice status
    voices = {}
    for engine_id, voice_list in all_voices.items():
        for vid in voice_list:
            voices[f"{engine_id}:{vid}"] = vm.voice_downloaded(vid)

    return {
        "voices": voices,
        "engines": list(status.get("engine_ids", [])),
        "active_engine": status["active_engine"],
        "active_voice": status["active_voice"],
        "voice_mode": status.get("voice_mode", "user_select"),
        "gpu_available": status.get("gpu_available"),
        "omnivoice_ready": status.get("omnivoice_ready", False),
        "zonos3_ready": status.get("zonos3_ready", False),
    }


@app.post("/api/talk/download-voices")
def talk_download_voices():
    """Download all Piper voice models for talk show personas."""
    from announcer.voice_manager import get_voice_manager
    vm = get_voice_manager()
    try:
        results = vm.download_all_voices()
        all_ok = all(results.values())
        database.set_setting("piper_downloaded", "true" if all_ok else "false")
        return {"status": "completed" if all_ok else "partial", "results": results}
    except Exception as e:
        logger.error(f"Voice download failed: {e}")
        return {"status": "failed", "error": str(e)}


@app.post("/api/tts/engine")
def set_tts_engine_endpoint(body: dict):
    """Switch TTS engine at runtime.

    Body: {"engine": "omnivoice" | "piper", "voice": "optional_voice_id"}
    """
    from announcer.voice_manager import get_voice_manager
    engine = body.get("engine")
    voice = body.get("voice")
    if not engine:
        return {"status": "error", "error": "Missing 'engine' field"}
    try:
        vm = get_voice_manager()
        vm.set_engine(engine, voice_id=voice)
        status = vm.get_status()
        return {
            "status": "ok",
            "active_engine": status["active_engine"],
            "active_voice": status["active_voice"],
            "gpu_available": status.get("gpu_available"),
        }
    except ValueError as e:
        return {"status": "error", "error": str(e)}
    except Exception as e:
        logger.error(f"Failed to set TTS engine: {e}")
        return {"status": "error", "error": str(e)}


@app.post("/api/tts/voice-mode")
def set_voice_mode_endpoint(body: dict):
    """Set voice selection mode.

    Body: {"mode": "user_select" | "random" | "context"}
    """
    from announcer.voice_manager import get_voice_manager
    mode = body.get("mode")
    if not mode:
        return {"status": "error", "error": "Missing 'mode' field"}
    try:
        vm = get_voice_manager()
        vm.set_voice_mode(mode)
        database.set_setting("tts_voice_mode", mode)
        return {"status": "ok", "voice_mode": mode}
    except Exception as e:
        logger.error(f"Failed to set voice mode: {e}")
        return {"status": "error", "error": str(e)}


@app.post("/api/tts/voice")
def set_tts_voice_endpoint(body: dict):
    """Set the active TTS voice.

    Body: {"voice": "The Trusted Morning Host"} or {"voice": "amy"}
    """
    from announcer.voice_manager import get_voice_manager
    voice = body.get("voice")
    if not voice:
        return {"status": "error", "error": "Missing 'voice' field"}
    try:
        vm = get_voice_manager()
        vm.set_voice(voice)
        return {"status": "ok", "active_voice": voice}
    except Exception as e:
        logger.error(f"Failed to set voice: {e}")
        return {"status": "error", "error": str(e)}


@app.post("/api/talk/guest-dismiss")
def talk_dismiss_guest():
    """Dismiss the current guest DJ takeover (user voted them off)."""
    outro = player_engine.get_player().context.talk.dismiss_guest_takeover()
    if outro:
        qm = _get_queue_manager()
        with qm._condition:
            qm._pending_talk_segments.insert(0, outro.to_queue_item())
        broadcast("queue_updated", {"queue": qm._get_display_queue()})
        return {"status": "dismissed", "outro": True}
    return {"status": "no_active_guest"}


@app.get("/api/talk/metadata-gaps")
def talk_metadata_gaps():
    """Songs the phone's connected talk couldn't name; catalog songs drop off once fixed."""
    from mobile_talk import metadata_gaps
    return metadata_gaps()


@app.get("/api/talk/personas")
def talk_personas():
    """List all available personas."""
    from announcer.personas import PERSONAS
    return {
        "personas": {
            pid: {
                "name": p.name,
                "voice_id": p.voice_id,
                "has_slot_bias": p.slot_bias is not None,
            }
            for pid, p in PERSONAS.items()
        }
    }


# ============================================================
# Onboarding Endpoints
# ============================================================

class OnboardRequest(BaseModel):
    song_ids: list


@app.get("/api/onboarding/songs")
def onboarding_songs():
    """Get neutral songs for the 'seed your taste' onboarding screen."""
    songs = database.get_neutral_centroid_songs(20)
    return {"songs": [dict(s) for s in songs]}


@app.post("/api/onboarding/complete")
def onboarding_complete(req: OnboardRequest):
    """Complete onboarding by recording taste seed signals."""
    session_id = _ensure_session()

    for song_id in req.song_ids:
        # Record onboard heart signal
        database.record_play_event(
            song_id=song_id,
            session_id=session_id,
            signal="onboard_heart",
            completion_pct=100.0,
        )
        # Also increment replay count to boost the song
        database.increment_replay_count(song_id)

    # Mark onboarding as complete
    database.set_setting("onboarding_complete", "true")

    # Start playing the first selected song
    if req.song_ids:
        song = database.get_song(req.song_ids[0])
        if song and song.get("filepath") and os.path.exists(song["filepath"]):
            p = player_engine.get_player()
            p.play_song(req.song_ids[0], song["filepath"], session_id)

    return {
        "status": "complete",
        "selected_count": len(req.song_ids),
        "session_id": session_id,
    }


@app.post("/api/onboarding/skip")
def onboarding_skip():
    """Skip onboarding - mark as complete with empty selection."""
    database.set_setting("onboarding_complete", "true")
    return {"status": "skipped"}


class OnboardingRefreshRequest(BaseModel):
    exclude_ids: list = []


@app.post("/api/onboarding/refresh")
def onboarding_refresh(req: OnboardingRefreshRequest):
    """Get new neutral song suggestions excluding already-shown songs."""
    exclude_ids = req.exclude_ids or []
    remaining = len(database.get_neutral_centroid_songs_excluding(9999, exclude_ids))
    songs = database.get_neutral_centroid_songs_excluding(20, exclude_ids)
    return {"songs": [dict(s) for s in songs], "remaining": remaining}


# ============================================================
# Command Endpoint
# ============================================================

def _execute_command_actions(actions: list, explanation: str,
                             p, qm, msm, song_id, session_id) -> dict:
    """Execute a list of tool-calling actions and return combined response."""
    results = []
    for act in actions:
        act_action = act.get("action")

        if act_action == "add_to_queue":
            song_ids = act.get("song_ids", [])
            position = act.get("position", "back")
            res = qm.add_manual(song_ids, position)
            added_ids = res["added"]
            skipped_ids = res["skipped"]
            entry = {"action": "add_to_queue", "song_ids": added_ids, "count": len(added_ids)}
            if skipped_ids:
                entry["skipped"] = skipped_ids
                entry["skipped_count"] = len(skipped_ids)
            results.append(entry)

        elif act_action == "play_song":
            sid = act.get("song_id")
            if sid:
                song = database.get_song(sid)
                if song and song.get("filepath") and os.path.exists(song["filepath"]):
                    pass  # Actual output observations own listening history.
                    p.play_song(sid, song["filepath"], session_id)
                    qm.request_rebuild()
                    results.append({"action": "play_song", "song_id": sid, "artist": song.get("artist"), "title": song.get("title")})

        elif act_action == "vibe_lock":
            enabled = act.get("enabled", True)
            if enabled:
                cs_id = p.get_current_song_id()
                if cs_id:
                    text_emb, audio_emb = _fetch_song_embeddings(cs_id)
                    msm.activate_vibe_lock(cs_id, text_emb, audio_embedding=audio_emb)
                    broadcast("vibe_lock_activated", {"song_id": cs_id})
                    results.append({"action": "vibe_lock", "enabled": True})
            else:
                msm.deactivate_vibe_lock()
                broadcast("vibe_lock_deactivated", {})
                results.append({"action": "vibe_lock", "enabled": False})

        elif act_action == "mood_shift":
            target = act.get("target_mood", "neutral")
            if msm.set_state(target):
                broadcast("mood_changed", {"state": target, "reason": "command"})
                database.record_mood_change(session_id, target, source="command")
                results.append({"action": "mood_shift", "target_mood": target})

        elif act_action == "set_filter":
            if "genre" in act:
                _session_database().set_setting("genre_filter", act["genre"])
                results.append({"action": "genre_filter", "genre": act["genre"]})
            if "artist" in act:
                _session_database().set_setting("artist_filter", act["artist"])
                results.append({"action": "artist_filter", "artist": act["artist"]})

        elif act_action == "clear_filters":
            _session_database().set_setting("genre_filter", "")
            _session_database().set_setting("artist_filter", "")
            results.append({"action": "clear_filters"})

        elif act_action == "exploration":
            level_map = {"low": 0.1, "medium": 0.5, "high": 0.9}
            level = level_map.get(act.get("level", "medium"), 0.5)
            _session_database().set_setting("exploration_level", str(level))
            results.append({"action": "exploration", "level": act.get("level", "medium")})

        elif act_action == "clear_queue":
            qm.clear_queue()
            results.append({"action": "clear_queue"})

        elif act_action == "skip":
            skip_result = queue_skip()
            results.append({"action": "skip", **skip_result})

        elif act_action == "pause":
            results.append(pause_playback())

        elif act_action == "resume":
            results.append(resume_playback())

        elif act_action == "heart":
            results.append(heart_current())

        elif act_action == "thumbs_down":
            results.append(thumbs_down_current())

        elif act_action == "sleep_timer":
            minutes = act.get("minutes", 30)
            st = _get_sleep_timer()
            st.start(minutes, fade_seconds=30, switch_to_chill=True)
            results.append({"action": "sleep_timer", "minutes": minutes})

    total_skipped = sum(r.get("skipped_count", 0) for r in results)
    if total_skipped > 0:
        explanation += f" ({total_skipped} song{'s' if total_skipped > 1 else ''} already in queue)"

    return {
        "actions": results,
        "explanation": explanation,
    }


@app.post("/api/command")
def handle_command(req: CommandRequest):
    """Handle natural language commands."""
    p = player_engine.get_player()
    qm = _get_queue_manager()
    msm = _get_mood_state_machine()

    # Build context
    song_id = p.get_current_song_id()
    current_song = dict(database.get_song(song_id)) if song_id else None
    msm_state = msm.get_state()
    archetype_name, _ = archetype_engine.detect_archetype()

    queue = []
    with qm._condition:
        for item in list(qm._queue)[:3]:
            queue.append({
                "song_id": item.get("song_id"),
                "artist": item.get("artist", ""),
                "title": item.get("title", ""),
            })

    context = {
        "current_song": current_song,
        "mood_state": msm_state,
        "queue": queue,
        "archetype": archetype_name,
    }

    # Parse the command
    from commands import parser as cmd_parser
    parsed = cmd_parser.parse_command(req.text, context)

    # Handle multi-step actions from tool-calling
    if "actions" in parsed and parsed["actions"]:
        return _execute_command_actions(
            parsed["actions"], parsed.get("explanation", "Done."),
            p, qm, msm, song_id, _history_session_id(),
        )

    action = parsed.get("action")

    # Execute the action
    if action == "mood_shift":
        target = parsed.get("target_mood", msm_state)
        if msm.set_state(target):
            broadcast("mood_changed", {"state": target, "reason": "command"})
            database.record_mood_change(_history_session_id(), target, source="command")
            return {"action": action, "target_mood": target, "explanation": parsed["explanation"]}
        return {"action": action, "explanation": f"Could not set mood to {target}"}

    elif action == "vibe_lock":
        if not song_id:
            return {"action": action, "explanation": "No song playing to lock"}
        text_emb, audio_emb = _fetch_song_embeddings(song_id)
        msm.activate_vibe_lock(song_id, text_emb, audio_embedding=audio_emb)
        broadcast("vibe_lock_activated", {"song_id": song_id})
        return {"action": action, "explanation": parsed["explanation"]}

    elif action == "vibe_unlock":
        msm.deactivate_vibe_lock()
        broadcast("vibe_lock_deactivated", {})
        return {"action": action, "explanation": parsed["explanation"]}

    elif action == "replay":
        result = queue_replay()
        if isinstance(result, dict) and result.get("status") == "replaying":
            return {"action": action, "explanation": parsed["explanation"]}
        return {"action": action, "explanation": "No song to replay"}

    elif action == "skip":
        result = queue_skip()
        if isinstance(result, dict) and result.get("status") == "skipped":
            return {"action": action, "explanation": parsed["explanation"], "next": result.get("next")}
        return {"action": action, "explanation": "Skip failed"}

    elif action == "undo_skip":
        result = undo_skip()
        return {"action": action, "explanation": "Going back" if result.get("success") else "Nothing to undo", **result}

    elif action == "heart":
        return heart_current()

    elif action == "thumbs_down":
        return thumbs_down_current()

    elif action == "pause":
        return pause_playback()

    elif action == "resume":
        return resume_playback()

    elif action == "volume_up":
        current_vol = p.get_volume() or 70
        new_vol = min(100, current_vol + 15)
        p.set_volume(new_vol)
        return {"action": action, "volume": new_vol, "explanation": f"Volume up to {new_vol}"}

    elif action == "volume_down":
        current_vol = p.get_volume() or 70
        new_vol = max(0, current_vol - 15)
        p.set_volume(new_vol)
        return {"action": action, "volume": new_vol, "explanation": f"Volume down to {new_vol}"}

    elif action == "set_volume":
        level = parsed.get("level")
        if level is None:
            return {"action": action, "explanation": "What volume? Try 'volume to 50'"}
        level = max(0, min(100, int(level)))
        p.set_volume(level)
        return {"action": action, "volume": level, "explanation": f"Volume set to {level}"}

    elif action == "clear_queue":
        with qm._condition:
            qm._queue.clear()
        broadcast("queue_updated", {"queue": []})
        return {"action": action, "explanation": parsed["explanation"]}

    elif action == "rebuild":
        qm.request_rebuild()
        return {"action": action, "explanation": "Rebuilding queue..."}

    elif action == "mode_switch":
        mode = parsed.get("mode")
        if mode is None:
            current_mode = _session_database().get_setting("current_mode") or "radio"
            mode = "normal" if current_mode == "radio" else "radio"
        _session_database().set_setting("current_mode", mode)
        with qm._condition:
            qm._queue.clear()
        broadcast("queue_updated", {"queue": []})
        return {"action": action, "mode": mode, "explanation": f"Switched to {mode} mode"}

    elif action == "exploration":
        level_str = parsed.get("level", "medium")
        level_map = {"low": 0.1, "medium": 0.5, "high": 0.9}
        level = level_map.get(level_str, 0.5)
        _session_database().set_setting("exploration_level", str(level))
        return {"action": action, "level": level_str, "explanation": parsed["explanation"]}

    elif action == "genre_filter":
        genre = parsed.get("genre", "")
        _session_database().set_setting("genre_filter", genre)
        qm.request_rebuild()
        return {"action": action, "genre": genre, "explanation": parsed["explanation"]}

    elif action == "crossmodal_search":
        query = parsed.get("query", "")
        if not query:
            return {"action": action, "explanation": "What sound are you looking for? Try 'sounds like midnight driving'"}
        if not config.MUQ_ENABLED:
            return {"action": action, "explanation": "Audio search not available (MuQ disabled)"}
        try:
            from llm.muq_engine import is_available, embed_texts
            if not is_available():
                return {"action": action, "explanation": "Audio embedding model not available"}
            text_embeds = embed_texts([query])
            if not text_embeds:
                return {"action": action, "explanation": "Failed to process search query"}
            from engine.retriever import get_chroma_collection
            audio_collection = get_chroma_collection(config.MUQ_AUDIO_COLLECTION)
            results = audio_collection.query(
                query_embeddings=text_embeds[0],
                n_results=10,
                include=["distances", "metadatas"],
            )
            songs = []
            for i in range(len(results["ids"][0])):
                sid = int(results["ids"][0][i])
                dist = results["distances"][0][i]
                meta = results["metadatas"][0][i]
                score = 1.0 - dist
                song = database.get_song(sid)
                if song:
                    songs.append({
                        "song_id": sid,
                        "score": round(score, 4),
                        "artist": song.get("artist", ""),
                        "title": song.get("title", ""),
                        "energy": float(meta.get("energy", 0.5)),
                        "valence": float(meta.get("valence", 0.5)),
                    })
            return {
                "action": action,
                "songs": songs,
                "query": query,
                "explanation": f"Found {len(songs)} songs matching '{query}'",
            }
        except Exception as e:
            return {"action": action, "explanation": f"Search failed: {e}"}

    elif action == "artist_filter":
        artist = parsed.get("artist", "")
        _session_database().set_setting("artist_filter", artist)
        qm.request_rebuild()
        return {"action": action, "artist": artist, "explanation": parsed["explanation"]}

    elif action == "folder_filter":
        folders_raw = parsed.get("folders", "")
        if isinstance(folders_raw, str):
            # Parse folder name from command text: match against known subfolders
            known = database.get_subfolders()
            folders_raw_lower = folders_raw.lower()
            matched = [f for f in known if folders_raw_lower in f.lower()]
            if matched:
                _session_database().set_setting("folder_filter", json.dumps(matched))
                qm.request_rebuild()
                return {"action": action, "folders": matched, "explanation": f"Restricted to {', '.join(matched)}"}
            return {"action": action, "explanation": f"No folder matching '{folders_raw}' found"}
        return {"action": action, "explanation": "Could not parse folder filter"}

    elif action == "clear_filters":
        _session_database().set_setting("genre_filter", "")
        _session_database().set_setting("artist_filter", "")
        _session_database().set_setting("folder_filter", "")
        qm.request_rebuild()
        return {"action": action, "explanation": "Filters cleared"}

    elif action == "play_song":
        query = parsed.get("query", "")
        if not query:
            # Bare "play" with no query → treat as resume
            return resume_playback()
        conn = database.get_connection()
        try:
            like = f"%{query.lower()}%"
            row = conn.execute(
                "SELECT id, filepath FROM songs WHERE LOWER(title) LIKE ? OR LOWER(artist) LIKE ? ORDER BY play_count DESC LIMIT 1",
                (like, like),
            ).fetchone()
        finally:
            conn.close()
        if row and row["filepath"] and os.path.exists(row["filepath"]):
            session_id = _ensure_session()
            pass  # Actual output observations own listening history.
            p.play_song(row["id"], row["filepath"], session_id)
            qm.request_rebuild()
            return {"action": action, "song_id": row["id"], "explanation": f"Playing: {query}"}
        return {"action": action, "explanation": f"No song found matching '{query}'"}

    elif action == "queue_info":
        with qm._condition:
            next_item = qm._queue[0] if qm._queue else None
        if next_item:
            return {
                "action": action,
                "next_song": f"{next_item.get('artist', '?')} - {next_item.get('title', '?')}",
                "queue_size": len(qm._queue),
                "explanation": f"Next up: {next_item.get('artist', '?')} - {next_item.get('title', '?')}",
            }
        return {"action": action, "explanation": "Queue is empty"}

    elif action == "why_this_song":
        if not current_song:
            return {"action": action, "explanation": "No song playing"}
        return {
            "action": action,
            "song": current_song,
            "explanation": parsed["explanation"],
        }

    elif action == "song_info":
        if current_song:
            return {
                "action": action,
                "song": current_song,
                "explanation": parsed["explanation"],
            }
        return {"action": action, "explanation": "No song playing"}

    elif action == "stop":
        p.stop()
        _close_current_session()
        return {"action": action, "explanation": "Playback stopped"}

    elif action == "help":
        from commands.parser import get_help_categories
        return {
            "action": "help",
            "explanation": parsed["explanation"],
            "commands": get_help_categories(),
        }

    elif action == "sleep_timer":
        minutes = parsed.get("minutes", 30)
        st = _get_sleep_timer()
        st.start(minutes, fade_seconds=30, switch_to_chill=True)
        return {"action": action, "minutes": minutes, "explanation": f"Sleep timer: {minutes} minutes"}

    elif action == "cancel_sleep":
        st = _get_sleep_timer()
        st.cancel()
        return {"action": action, "explanation": "Sleep timer cancelled"}

    elif action == "talk_show":
        enabled = parsed.get("enabled", "true")
        enabled_str = str(enabled).lower()
        allowed = {"talk_segments_enabled", "talk_caller_enabled", "talk_monologue_enabled",
                    "talk_guest_takeover_enabled"}
        for key in allowed:
            _session_database().set_setting(key, enabled_str)
        if enabled_str != "true":
            player_engine.get_player().context.talk.reset_talk_counters()
        return {
            "action": action,
            "enabled": enabled_str == "true",
            "explanation": f"Talk show {'enabled' if enabled_str == 'true' else 'disabled'}",
        }

    elif action == "custom":
        return {"action": action, "explanation": parsed["explanation"]}

    elif action == "set_filter":
        results = []
        if "genre" in parsed:
            genre = parsed["genre"]
            _session_database().set_setting("genre_filter", genre)
            results.append(f"genre={genre}")
        if "artist" in parsed:
            artist = parsed["artist"]
            _session_database().set_setting("artist_filter", artist)
            results.append(f"artist={artist}")
        if results:
            qm.request_rebuild()
            return {"action": "set_filter", "changes": results, "explanation": "Filter applied: " + ", ".join(results)}
        return {"action": action, "explanation": "No filter specified"}

    else:
        return {
            "action": action,
            "explanation": f"Unknown action: {action}. Try 'help' for available commands.",
        }


# ── Energy Rating Page (PR 0: calibration fixture helper) ──

RATINGS_FILE = os.path.join(config.DATA_DIR, "test_fixtures", "energy_ratings.json")

def _load_ratings():
    try:
        with open(RATINGS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None

def _save_ratings(payload):
    os.makedirs(os.path.dirname(RATINGS_FILE), exist_ok=True)
    with open(RATINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)

RATING_HTML_PATH = os.path.join(os.path.dirname(__file__), "templates", "rate_songs.html")

with open(RATING_HTML_PATH, encoding="utf-8") as _f:
    _RATING_HTML_TEMPLATE = _f.read()

@app.get("/api/admin/rate-songs", response_class=HTMLResponse)
async def rating_page():
    """Render the energy rating form for the calibration fixture."""
    return HTMLResponse(_RATING_HTML_TEMPLATE)

@app.get("/api/admin/rating-candidates")
async def rating_candidates():
    """Return 30 candidate songs for rating."""
    songs = database.get_rating_candidates()
    existing = _load_ratings()
    return {"songs": songs, "existing": existing}

@app.post("/api/admin/save-ratings")
async def save_ratings(payload: dict):
    """Save energy ratings JSON to data/test_fixtures/energy_ratings.json."""
    if "ratings" not in payload:
        raise HTTPException(400, "Missing 'ratings' key in payload")
    existing = _load_ratings() or {"_meta": {}, "ratings": {}}
    existing["ratings"].update(payload["ratings"])
    existing["_meta"]["updated_at"] = datetime.now().isoformat()
    existing["_meta"]["count"] = len(existing["ratings"])
    _save_ratings(existing)
    return {"ok": True, "path": RATINGS_FILE, "count": len(existing["ratings"])}

@app.post("/api/admin/clear-ratings")
async def clear_ratings():
    """Delete the ratings fixture file."""
    if os.path.exists(RATINGS_FILE):
        os.remove(RATINGS_FILE)
    return {"ok": True}


class ReprocessRequest(BaseModel):
    reembed: bool = False
    recluster: bool = False


@app.post("/api/admin/reprocess-energy")
def api_reprocess_energy(payload: ReprocessRequest):
    """Re-analyze audio features, re-normalize energy across all songs.

    Runs in a background daemon thread. Progress visible at GET /api/ingest/progress.
    Skips LLM tagging, acestep, and WhisperX — pure CPU + DB.
    """
    from ingest.reprocess_energy import reprocess_energy

    progress = pipeline.get_ingest_progress()
    if progress["running"]:
        return {"status": "already_running", "phase": progress["phase"]}

    def _run():
        try:
            result = reprocess_energy(reembed=payload.reembed, recluster=payload.recluster)
            logger.info("Reprocess energy complete: %s", result)
        except Exception as e:
            logger.error("Reprocess energy failed: %s", e)

    started = pipeline.start_job(lambda: _catalog_ingest_activity.track(_run)())
    if not started:
        progress = pipeline.get_ingest_progress()
        return {"status": "already_running", "phase": progress.get("phase")}
    return {"status": "started", "reembed": payload.reembed, "recluster": payload.recluster}


@app.get("/api/admin/reprocess-status")
async def api_reprocess_status():
    """Get current reprocess progress (polls from IngestPanel)."""
    return pipeline.get_ingest_progress()


# ── User energy correction endpoints (PR 3) ──


class UserEnergyRequest(BaseModel):
    value: float


@app.post("/api/songs/{song_id}/user-energy")
def api_set_user_energy(song_id: int, payload: UserEnergyRequest):
    """Set the user's energy rating for a song (0.0-1.0)."""
    value = max(0.0, min(1.0, payload.value))
    database.set_user_energy(song_id, value)
    return {"ok": True, "effective_energy": database.get_effective_energy(song_id)}


@app.delete("/api/songs/{song_id}/user-energy")
def api_clear_user_energy(song_id: int):
    """Clear the user's energy rating for a song."""
    database.clear_user_energy(song_id)
    return {"ok": True, "effective_energy": database.get_effective_energy(song_id)}


@app.get("/api/calibration/sample")
async def calibration_sample(n: int = 20):
    """Get n diverse songs for the calibration panel."""
    return {"songs": database.get_calibration_sample(n)}


@app.get("/api/calibration/anchors")
async def calibration_anchors():
    """Get example songs per energy band for calibration panel anchors."""
    return {
        "hot": database.get_top_anchors_for_energy(0.75, 1.0, 3),
        "warm": database.get_top_anchors_for_energy(0.5, 0.75, 3),
        "mellow": database.get_top_anchors_for_energy(0.25, 0.5, 3),
        "cold": database.get_top_anchors_for_energy(0.0, 0.25, 3),
    }


@app.post("/api/shutdown")
async def api_shutdown():
    """Gracefully stop managed subprocesses before exit."""
    logger.info("Received graceful shutdown request")
    await _shutdown_runtime()
    return {"status": "shutting_down"}


async def _shutdown_runtime():
    global _server_ready
    _server_ready = False
    try:
        await _mobile_hosting.disable()
    except Exception:
        logger.warning("Mobile gateway cleanup incomplete; admission remains disabled")
    from engine.lifecycle import shutdown_runtime
    await shutdown_runtime(
        queue=_playback_sessions, player=None,
        processes=get_process_manager() if config.PROC_MGR_ENABLED else None,
        broadcaster=getattr(app.state, '_broadcast_worker', None),
        startup_stop=getattr(app.state, '_startup_stop', None),
        startup_threads=tuple(getattr(app.state, '_startup_threads', ())),
    )
    # The native player is optional and is never constructed merely to stop it.
    if _native_player is not None:
        await asyncio.to_thread(_native_player.shutdown)


_media_service = None


def _get_media_service():
    """Create private generated-media storage only after an authorized request."""
    global _media_service
    if _media_service is None:
        with _singleton_lock:
            if _media_service is None:
                from media_service import MediaService
                _media_service = MediaService(
                    config.MUSIC_DIR,
                    (config.TTS_CACHE_DIR, os.path.join(config.DATA_DIR, "dj_effect_cache")),
                    os.path.join(config.DATA_DIR, "media_resources"), database.get_song,
                )
    return _media_service


from media_service import create_media_router
from frontend_hosting import mount_frontend
from playback_api import create_playback_router, PlaybackEventHub


class _LazyPlaybackSessions:
    def __getattr__(self, name):
        return getattr(_get_playback_sessions(), name)


_playback_hub = PlaybackEventHub()

# Portable services are lazy: importing the app never opens production vectors
# or installs the additive synchronization schema. HTTP sync work runs in the
# FastAPI worker pool, outside playback/session locks.
from portable_api import create_portable_router, native_authorizer
from portable_server import ServerCatalog
from portable_sync import PortableProfileStore

_portable_catalog = None
_portable_catalog_lock = threading.Lock()


def _get_portable_store():
    return PortableProfileStore()


def _get_portable_catalog():
    global _portable_catalog
    with _portable_catalog_lock:
        if _portable_catalog is None:
            _portable_catalog = ServerCatalog(_get_portable_store())
        return _portable_catalog

from mobile_hosting import MobileHosting, create_mobile_hosting_router, read_parent_capability

_mobile_hosting = MobileHosting(_get_portable_store,
                               os.path.join(config.DATA_DIR, "mobile", "identity.dpapi"),
                               catalog_factory=_get_portable_catalog,
                               ingest_busy=lambda: _catalog_ingest_activity.busy() or pipeline.get_ingest_progress()["running"],
                               ingest_epoch=_catalog_ingest_activity.epoch)
app.include_router(create_mobile_hosting_router(_mobile_hosting))
app.include_router(create_media_router(_get_media_service))
app.include_router(create_playback_router(_LazyPlaybackSessions(), _playback_hub,
                                         desktop_claim=player_engine.claim))
app.include_router(create_portable_router(_get_portable_store, _get_portable_catalog))
from feel_service import FeelService
from feels_api import create_feels_router


def _get_feel_service():
    return FeelService(_get_portable_store())


def _feel_station_ids():
    return _get_feel_service().active_station_ids()


# Every desktop queue reads the persisted feel station, including after a restart.
from engine.queue import QueueManager as _QueueManager
_QueueManager.feel_station_ids = staticmethod(_feel_station_ids)


def _on_feel_station_change():
    _get_queue_manager().request_rebuild()


app.include_router(create_feels_router(_get_feel_service, on_station_change=_on_feel_station_change))
# Register the API boundary before the catch-all client mount. Starlette matches
# routes in registration order, so a Mount("/") registered first would answer
# /api/auth/* itself (404) and the client could never learn it needs to sign in.
# Private routes stay masked by the middleware's 401 gate, which hides this bug.
app.state.security = ApiSecurity(_server_settings.security,
                                 native_authorizer=native_authorizer(lambda: PortableProfileStore(initialize=False))).install(app)
mount_frontend(app, os.environ.get("RADIO_FRONTEND_DIST") or os.path.join(config.BASE_DIR, "frontend", "dist"))


if __name__ == "__main__":
    _mobile_hosting.capability = read_parent_capability()
    uvicorn.run(app, host=_server_settings.bind_host, port=config.API_PORT,
                proxy_headers=False, ssl_certfile=_server_settings.tls_cert_file,
                ssl_keyfile=_server_settings.tls_key_file)
