from fastapi import APIRouter, Request, BackgroundTasks, Query, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from backend.version import APP_VERSION, APP_COMMIT, version_label
from backend.db.database import get_db
from backend.db.models import ProcessedFile, RejectedFile, ErrorLog, CleanupLog, WatcherLog
from sqlalchemy.orm import Session
from fastapi import Depends
from loguru import logger
import os
from collections import deque

from backend.core.cleanup import run_manual_cleanup
from backend.core.directory_service import directory_service
from backend.core.ignore_service import ignore_service 
from pydantic import BaseModel

class CleanupRequest(BaseModel):
    origin_dir: str
    malayalam_dest: str
    english_dest: str
    dry_run: bool = True

router = APIRouter()
templates = Jinja2Templates(directory="frontend/templates")
templates.env.globals.update(app_version=version_label(), app_commit=APP_COMMIT)

@router.get("/health")
async def health():
    """Lightweight liveness check for uptime monitors / Docker healthchecks"""
    from backend.core.watcher import watcher_manager
    return {
        "status": "ok",
        "watcher": "running" if watcher_manager.is_running else "stopped",
        "version": APP_VERSION,
        "commit": APP_COMMIT,
    }

# HEAD is accepted so uptime monitors pinging "/" don't get 405
@router.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def dashboard(request: Request, db: Session = Depends(get_db)):
    recent_files = db.query(ProcessedFile).order_by(ProcessedFile.created_at.desc()).limit(50).all()
    rejected_files = db.query(RejectedFile).order_by(RejectedFile.created_at.desc()).limit(20).all()
    from datetime import datetime, timedelta
    since = datetime.utcnow() - timedelta(hours=24)  # older errors are on /api/logs/errors
    error_logs = db.query(ErrorLog).filter(ErrorLog.timestamp >= since).order_by(ErrorLog.timestamp.desc()).limit(5).all()
    from backend.core.watcher import watcher_manager
    watch_path = watcher_manager.watched_path or "Not Active"
    
    return templates.TemplateResponse(request, "dashboard.html", {
        "recent_files": recent_files,
        "rejected_files": rejected_files,
        "error_logs": error_logs,
        "watch_path": watch_path
    })

@router.get("/cleanup", response_class=HTMLResponse)
async def cleanup_page(request: Request):
    from backend.core.config_service import config_service
    config = config_service.get_all_settings()
    logger.info(f"Rendering cleanup page with config keys: {list(config.keys())}")
    return templates.TemplateResponse(request, "cleanup.html", {"config": config})

@router.get("/api/debug/dump_config")
async def debug_dump_config():
    """Diagnostic endpoint to see the full config object (secrets masked)"""
    from backend.core.config_service import config_service
    config = config_service.get_all_settings()
    if config.get("TMDB_API_KEY"):
        config["TMDB_API_KEY"] = "****" + config["TMDB_API_KEY"][-4:]
    return config

@router.post("/api/cleanup/start")
async def start_cleanup(
    request: Request,
    background_tasks: BackgroundTasks,
    origin: str = Query(None),
    malayalam_dest: str = Query(None),
    english_dest: str = Query(None),
    dry_run: bool = Query(True)
):
    from backend.core.cleanup import run_manual_cleanup, cleanup_manager
    
    # Try to parse JSON body manually to avoid 422 if it's malformed
    body_data = {}
    try:
        body_data = await request.json()
    except Exception:
        pass

    # Consolidate inputs (Body takes priority, but ONLY if they are valid strings)
    # The logs showed the frontend sending {}, so we check for string type
    def get_val(key, default):
        v = body_data.get(key)
        if isinstance(v, str): return v
        return default

    final_origin = get_val("origin_dir", origin)
    final_mal = get_val("malayalam_dest", malayalam_dest)
    final_eng = get_val("english_dest", english_dest)
    
    # Check dry_run (can be bool or string from query)
    final_dry = body_data.get("dry_run")
    if final_dry is None: final_dry = dry_run
    if isinstance(final_dry, str): final_dry = final_dry.lower() == "true"

    logger.info(f"Consolidated cleanup parameters: origin={final_origin}, mal={final_mal}, eng={final_eng}, dry={final_dry}")

    if not all([final_origin, final_mal, final_eng]):
        logger.error(f"Missing cleanup parameters: {final_origin}, {final_mal}, {final_eng}")
        return {"error": "Missing required parameters (origin, malayalam_dest, english_dest)"}

    # Relaxed root: allow anything under /media (our primary volume)
    ALLOWED_ROOTS = ["/media"]
    
    # Safety guard: ensure paths resolve inside allowed roots (blocks "/media/../etc", "/media2")
    def is_allowed(path):
        real = os.path.realpath(path)
        return any(os.path.commonpath([real, root]) == root for root in ALLOWED_ROOTS)

    for p, name in [(final_origin, "origin"), (final_mal, "malayalam"), (final_eng, "english")]:
        if not is_allowed(p):
            msg = f"Invalid {name} path: {p}. Must start with {' or '.join(ALLOWED_ROOTS)}"
            logger.error(msg)
            return {"error": msg}
    
    if cleanup_manager.is_running:
        return {"status": "error", "message": "Cleanup already in progress"}

    background_tasks.add_task(
        run_manual_cleanup,
        final_origin,
        final_mal,
        final_eng,
        final_dry
    )
    
    return {
        "status": "success", 
        "message": "Cleanup started in background",
        "mode": "dry_run" if final_dry else "live"
    }

@router.post("/api/cleanup/stop")
async def stop_cleanup():
    from backend.core.cleanup import cleanup_manager
    cleanup_manager.stop()
    return {"status": "success", "message": "Stop signal sent"}

@router.get("/api/cleanup/status")
async def get_cleanup_status():
    from backend.core.cleanup import cleanup_manager
    return {
        "is_running": cleanup_manager.is_running,
        "should_stop": cleanup_manager.should_stop,
        "current_file": cleanup_manager.current_file
    }

@router.get("/api/logs/errors")
async def get_error_logs(limit: int = 50, db: Session = Depends(get_db)):
    """
    Retrieve recent error logs.
    """
    error_logs = db.query(ErrorLog).order_by(ErrorLog.timestamp.desc()).limit(limit).all()
    
    return [{
        "id": log.id,
        "timestamp": log.timestamp.isoformat(),
        "level": log.level,
        "source": log.source,
        "message": log.message,
        "traceback": log.traceback
    } for log in error_logs]

@router.get("/api/logs/cleanup")
async def get_cleanup_logs(limit: int = 100, db: Session = Depends(get_db)):
    """
    Retrieve recent cleanup operation logs.
    """
    cleanup_logs = db.query(CleanupLog).order_by(CleanupLog.timestamp.desc()).limit(limit).all()
    
    return [{
        "id": log.id,
        "timestamp": log.timestamp.isoformat(),
        "operation_type": log.operation_type,
        "file_path": log.file_path,
        "destination": log.destination,
        "status": log.status,
        "details": log.details
    } for log in cleanup_logs]

@router.get("/api/processed/history")
async def get_processed_history(limit: int = 50, db: Session = Depends(get_db)):
    rows = db.query(ProcessedFile).order_by(ProcessedFile.created_at.desc()).limit(limit).all()
    return [{
        "id": r.id,
        "filename": r.filename,
        "original_path": r.original_path,
        "destination_path": r.destination_path,
        "movie_name": r.movie_name,
        "year": r.year,
        "language": r.language,
        "quality_score": r.quality_score,
        "action": r.action,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    } for r in rows]

@router.post("/api/processed/reverse/{processed_id}")
async def reverse_processed_change(processed_id: int, db: Session = Depends(get_db)):
    from backend.core.file_ops import move_file
    row = db.query(ProcessedFile).filter(ProcessedFile.id == processed_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Processed history item not found")

    if not row.destination_path or not row.original_path:
        raise HTTPException(status_code=400, detail="Missing source/destination path in history")

    if not move_file(row.destination_path, row.original_path):
        raise HTTPException(status_code=400, detail="Reverse move failed")

    db.delete(row)
    db.commit()
    return {"status": "success", "message": "Change reversed"}

@router.get("/monitoring")
async def monitoring_redirect():
    """Redirect legacy monitoring link to dashboard"""
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="/")

@router.get("/api/monitoring/stats")
async def get_monitoring_stats(db: Session = Depends(get_db)):
    """Get system statistics for monitoring"""
    from datetime import datetime, timedelta
    from sqlalchemy import func
    from backend.core.watcher import watcher_manager
    
    today = datetime.utcnow().date()
    
    # Count files processed today
    processed_today = db.query(func.count(ProcessedFile.id)).filter(
        func.date(ProcessedFile.created_at) == today
    ).scalar() or 0
    
    # Count errors today
    errors_today = db.query(func.count(WatcherLog.id)).filter(
        WatcherLog.action == "failed",
        func.date(WatcherLog.timestamp) == today
    ).scalar() or 0
    
    # Count ignored today
    ignored_today = db.query(func.count(WatcherLog.id)).filter(
        WatcherLog.action == "ignored",
        func.date(WatcherLog.timestamp) == today
    ).scalar() or 0
    
    # Get last activity
    last_activity = db.query(WatcherLog).order_by(WatcherLog.timestamp.desc()).first()
    last_activity_time = last_activity.timestamp.isoformat() if last_activity else None
    
    status = watcher_manager.get_status()
    
    return {
        "processed_today": processed_today,
        "errors_today": errors_today,
        "ignored_today": ignored_today,
        "last_activity": last_activity_time,
        "watcher_status": "running" if status["is_running"] else "stopped",
        "watched_path": status["watched_path"]
    }

@router.post("/api/monitoring/watcher/stop")
async def stop_watcher():
    from backend.core.watcher import watcher_manager
    watcher_manager.stop()
    return {"status": "success", "message": "Watcher stopped"}

@router.post("/api/monitoring/watcher/start")
async def start_watcher():
    from backend.core.watcher import watcher_manager
    watcher_manager.start()
    return {"status": "success", "message": "Watcher started"}

@router.post("/api/monitoring/watcher/restart")
async def restart_watcher():
    from backend.core.watcher import watcher_manager
    watcher_manager.restart()
    return {"status": "success", "message": "Watcher restarted"}

@router.post("/api/monitoring/watcher/rescan-skipped")
async def rescan_skipped():
    """Queue every file left in the input folder again (except ones the user ignored)"""
    from backend.core.watcher import watcher_manager
    if not watcher_manager.rescan_skipped():
        return JSONResponse(status_code=409, content={"status": "error", "message": "Watcher is not running"})
    return {"status": "success", "message": "Rescan started"}

@router.get("/api/monitoring/activity")
async def get_monitoring_activity(limit: int = 50, db: Session = Depends(get_db)):
    """Get recent watcher + cleanup activity"""
    watcher_rows = db.query(WatcherLog).order_by(WatcherLog.timestamp.desc()).limit(limit).all()
    cleanup_rows = db.query(CleanupLog).order_by(CleanupLog.timestamp.desc()).limit(limit).all()

    def parse_reason(reason: str):
        language = None
        destination = None
        if reason:
            parts = [p.strip() for p in reason.split('|')]
            for part in parts:
                low = part.lower()
                if low.startswith('language:'):
                    language = part.split(':', 1)[1].strip()
                if low.startswith('moved to:'):
                    destination = part.split(':', 1)[1].strip()
        return language, destination

    combined = []
    for log in watcher_rows:
        language, destination = parse_reason(log.reason or "")
        combined.append({
            "id": f"watcher-{log.id}",
            "timestamp": log.timestamp.isoformat(),
            "event_type": log.event_type,
            "file_path": log.file_path,
            "action": log.action,
            "reason": log.reason,
            "language": language,
            "destination": destination,
            "source": "watcher",
        })

    for log in cleanup_rows:
        language = None
        if log.details and 'Language Code:' in log.details:
            language = log.details.split('Language Code:')[-1].strip()
        combined.append({
            "id": f"cleanup-{log.id}",
            "timestamp": log.timestamp.isoformat(),
            "event_type": log.operation_type,
            "file_path": log.file_path,
            "action": log.status if log.status else log.operation_type,
            "reason": log.details,
            "language": language,
            "destination": log.destination,
            "source": "cleanup",
        })

    combined.sort(key=lambda x: x['timestamp'], reverse=True)
    return combined[:limit]

# ---------- Watch folder and manual matching ----------

LOW_CONFIDENCE = "Low TMDB confidence"
HIDDEN_ACTIONS = ("processed", "rejected", "ignored")  # shown elsewhere, or chosen by the user

class MatchRequest(BaseModel):
    file_path: str
    tmdb_id: int

def watch_dir():
    from backend.core.watcher import watcher_manager
    from backend.core.config_service import config_service
    return watcher_manager.watched_path or config_service.get_setting("INPUT_DIR")

def checked_watch_file(file_path: str):
    """The file's real path if it is a media file inside the watch folder, else a 400/404"""
    from backend.core.processor import is_media_file
    root = watch_dir()
    if not root or not file_path:
        raise HTTPException(status_code=400, detail="No watch folder is set")
    real, real_root = os.path.realpath(file_path), os.path.realpath(root)
    if os.path.commonpath([real, real_root]) != real_root or not is_media_file(real):
        raise HTTPException(status_code=400, detail="Only media files in the watch folder can be matched")
    if not os.path.isfile(real):
        raise HTTPException(status_code=404, detail="File is no longer in the watch folder")
    return real

@router.get("/api/watch-folder")
def get_watch_folder(limit: int = 50, db: Session = Depends(get_db)):
    """
    Files still waiting in the watch folder, one row per file with its latest outcome
    (working, skipped, failed), newest first. Low-confidence movies can be matched by hand.
    """
    from sqlalchemy import func
    latest = db.query(func.max(WatcherLog.id)).group_by(WatcherLog.file_path)
    rows = (
        db.query(WatcherLog)
        .filter(WatcherLog.id.in_(latest), WatcherLog.action.notin_(HIDDEN_ACTIONS))
        .order_by(WatcherLog.id.desc())
        .limit(500)
        .all()
    )
    items = []
    for row in rows:
        if not os.path.isfile(row.file_path):
            continue  # moved or deleted outside Filearr
        reason = row.reason or ""
        items.append({
            "file_path": row.file_path,
            "filename": os.path.basename(row.file_path),
            "action": row.action,
            "reason": reason,
            "timestamp": row.timestamp.isoformat(),
            "needs_match": row.action == "skipped" and reason == LOW_CONFIDENCE,
        })
        if len(items) >= limit:
            break
    return items

@router.get("/api/match/candidates")
def get_match_candidates(file_path: str, query: str = None, year: int = None):
    """TMDB films this file might be, best first; with query (and year), a search by hand"""
    from backend.core.tmdb import search_candidates
    real = checked_watch_file(file_path)
    try:
        candidates = search_candidates(os.path.basename(real), query=query, year=year)
    except Exception as e:
        logger.error(f"TMDB candidate search failed for {real}: {e}")
        raise HTTPException(status_code=502, detail="Could not reach TMDB. Try again in a moment.")
    return {"filename": os.path.basename(real), "candidates": candidates}

@router.post("/api/match/apply")
def apply_match(req: MatchRequest):
    """File a movie under the TMDB match the user picked"""
    from backend.core.processor import process_with_match
    from backend.core.watcher import watcher_manager, log_watcher_event
    real = checked_watch_file(req.file_path)
    # Keep the watcher off this file while it is being moved
    with watcher_manager.pending_lock:
        if req.file_path in watcher_manager.pending or real in watcher_manager.pending:
            return JSONResponse(status_code=409, content={"status": "error", "message": "Filearr is checking this file right now. Try again in a minute."})
        watcher_manager.pending.add(real)
    try:
        result = process_with_match(real, req.tmdb_id)
    except Exception as e:
        logger.error(f"Manual match failed for {real}: {e}")
        log_watcher_event("manual", real, "failed", str(e))
        return JSONResponse(status_code=502, content={"status": "error", "message": f"Could not file it: {e}"})
    finally:
        with watcher_manager.pending_lock:
            watcher_manager.pending.discard(real)
    log_watcher_event("manual", real, result.get("status", "processed"), result.get("reason"))
    if result.get("status") != "processed":
        return JSONResponse(status_code=400, content={"status": "error", "message": result.get("reason") or "Not filed"})
    return {"status": "success", "message": result.get("reason")}

@router.get("/api/ignore/patterns")
async def get_ignore_patterns():
    """Get all ignore patterns"""
    patterns = ignore_service.get_ignore_patterns()
    return {"patterns": patterns}

@router.post("/api/ignore/add")
async def add_ignore_pattern(pattern: str):
    """Add a new ignore pattern"""
    if not pattern or not pattern.strip():
        return JSONResponse(
            status_code=400,
            content={"error": "Pattern cannot be empty"}
        )
    
    success = ignore_service.add_pattern(pattern.strip())
    if success:
        return {"status": "success", "pattern": pattern.strip()}
    else:
        return JSONResponse(
            status_code=500,
            content={"error": "Failed to add pattern"}
        )

@router.delete("/api/ignore/remove")
async def remove_ignore_pattern(pattern: str):
    """Remove an ignore pattern"""
    success = ignore_service.remove_pattern(pattern)
    if success:
        return {"status": "success", "pattern": pattern}
    else:
        return JSONResponse(
            status_code=500,
            content={"error": "Failed to remove pattern"}
        )

@router.get("/api/ignore/files")
async def get_ignored_files():
    """Get all specifically ignored files"""
    files = ignore_service.get_ignored_files()
    return {"files": files}

@router.post("/api/ignore/file/add")
async def add_ignored_file(file_path: str, reason: str = None):
    """Add a specific file to ignore list"""
    if not file_path or not file_path.strip():
        return JSONResponse(
            status_code=400,
            content={"error": "File path cannot be empty"}
        )
    
    success = ignore_service.add_ignored_file(file_path.strip(), reason)
    if success:
        return {"status": "success", "file_path": file_path.strip()}
    else:
        return JSONResponse(
            status_code=500,
            content={"error": "Failed to add file to ignore list"}
        )

@router.delete("/api/ignore/file/remove")
async def remove_ignored_file(file_path: str):
    """Remove a specific file from ignore list"""
    success = ignore_service.remove_ignored_file(file_path)
    if success:
        return {"status": "success", "file_path": file_path}
    else:
        return JSONResponse(
            status_code=500,
            content={"error": "Failed to remove file from ignore list"}
        )
@router.get("/api/debug/logs")
async def get_system_logs():
    """Diagnostic endpoint to read the log file"""
    from backend.config.settings import settings
    log_path = os.path.join(settings.DATA_DIR, "filearr.log")
    if not os.path.exists(log_path):
        return {"error": "Log file not found"}
    with open(log_path, "r") as f:
        # Get last 100 lines
        lines = deque(f, maxlen=100)
        return {"logs": list(lines)}

@router.get("/api/debug/ls")
async def debug_list_files(path: str = "/media"):
    """Diagnostic endpoint to see what the container sees"""
    if not os.path.exists(path):
        return {"error": f"Path {path} not found"}
    
    structure = []
    try:
        for root, dirs, files in os.walk(path):
            # Limit depth for safety or just show everything if it's a small path
            rel_path = os.path.relpath(root, path)
            structure.append({
                "path": rel_path,
                "dirs": dirs,
                "files": files
            })
            if len(structure) > 100: # Safety break
                break
        return {"structure": structure}
    except Exception as e:
        return {"error": str(e)}
