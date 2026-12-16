import asyncio, json, logging, uuid, uvicorn
import os
import re
from urllib.parse import parse_qs, urlsplit
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

from fastapi import FastAPI, HTTPException, UploadFile, File, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, Field, field_validator
from langchain_core.documents import Document

from utils.adio_processing import YouTubeDownloadError, process_audio_input
from utils.pdf_upload import InvalidDocumentError, SUPPORTED_DOCUMENT_EXTENSIONS, load_any_document
from core.transcribe_gemini import (
    combine_transcript_text,
    normalize_transcription_language,
    transcribe_chunks,
)
from core.summerize import generate_lesson_materials
from core.reg_engine import (
    build_reg_chain,
    load_reg_chain,
    ask_question as run_ask_question,
    stream_question,
    clear_chat_memory,
    restore_chat_memory,
)
from core.data_base import (
    check_db_connection,
    delete_lesson_chat_messages,
    get_lesson_by_id,
    get_lesson_chat_messages,
    get_user_history,
    init_db,
    save_lesson,
    save_lesson_chat_message,
)
from core.auth import auth_router, decode_access_token, migrate_legacy_auth_users

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
logger = logging.getLogger("Lumen.ai")

FRONTEND_DIR, DOWNLOADS_DIR = BASE_DIR / "frontend", BASE_DIR / "downloads"

app = FastAPI(title="Lumen.ai API", version="1.0.0")
default_origins = (
    "http://localhost:5500,http://127.0.0.1:5500,"
    "http://localhost:8000,http://127.0.0.1:8000"
)
allowed_origins = [
    origin.strip()
    for origin in os.getenv("CORS_ORIGINS", default_origins).split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"]
)
init_db()
migrated_users = migrate_legacy_auth_users()
if migrated_users:
    logger.info("Migrated %s legacy authentication accounts.", migrated_users)
app.include_router(auth_router)

security = HTTPBearer(auto_error=False)
sessions, MAX_SESSIONS = {}, 50
MAX_DOCUMENT_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_CONCURRENT_PROCESSING = int(os.getenv("LUMEN_MAX_PROCESSING_JOBS", "1"))
if MAX_CONCURRENT_PROCESSING < 1:
    raise RuntimeError("LUMEN_MAX_PROCESSING_JOBS must be at least 1.")
processing_slots = asyncio.Semaphore(MAX_CONCURRENT_PROCESSING)


async def acquire_processing_slot() -> None:
    if processing_slots.locked():
        raise HTTPException(
            status_code=503,
            detail="The server is busy processing another lesson. Please try again shortly.",
            headers={"Retry-After": "30"},
        )
    await processing_slots.acquire()

def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security)):
    if not credentials:
        return None
    return decode_access_token(credentials.credentials)


def require_gemini_configuration() -> None:
    if not os.getenv("GEMINI_API_KEY", "").strip():
        raise HTTPException(503, "AI processing is not configured. Set GEMINI_API_KEY and restart the app.")


def gemini_service_error(error: Exception) -> HTTPException | None:
    """Translate Gemini quota and temporary availability failures for API clients."""
    message = str(error).upper()
    if any(marker in message for marker in ("RESOURCE_EXHAUSTED", "GOOGLERATELIMITERROR", "429 TOO MANY REQUESTS")):
        return HTTPException(
            status_code=429,
            detail=(
                "Gemini API quota is exhausted. Wait for the quota to reset or "
                "review this project's limits and billing in Google AI Studio."
            ),
        )
    if any(marker in message for marker in ("UNAVAILABLE", "503 SERVICE UNAVAILABLE", "GOOGLEMODELUNAVAILABLEERROR")):
        return HTTPException(
            status_code=503,
            detail="Gemini is temporarily unavailable. Please try again shortly.",
            headers={"Retry-After": "60"},
        )
    return None


def validate_youtube_url(url: str) -> str:
    """Reject non-YouTube targets before yt-dlp makes outbound requests."""
    try:
        parsed = urlsplit(url)
        hostname = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError:
        raise HTTPException(status_code=400, detail="A valid YouTube URL is required.")

    allowed_hosts = {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "www.youtu.be",
    }
    if hostname.endswith("youtu.be"):
        video_id = parsed.path.strip("/").split("/", 1)[0]
    elif parsed.path == "/watch":
        video_id = parse_qs(parsed.query).get("v", [""])[0]
    else:
        path_parts = parsed.path.strip("/").split("/")
        video_id = (
            path_parts[1]
            if len(path_parts) == 2 and path_parts[0] in {"embed", "shorts", "live"}
            else ""
        )
    if (
        parsed.scheme not in {"http", "https"}
        or hostname not in allowed_hosts
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 80, 443}
        or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id)
    ):
        raise HTTPException(status_code=400, detail="A valid YouTube video URL is required.")
    return url

if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")

class ProcessRequest(BaseModel):
    url: str = Field(min_length=1, max_length=2048)
    language: str = Field(default="english", min_length=1, max_length=50)

    @field_validator("language")
    @classmethod
    def validate_language(cls, value: str) -> str:
        return normalize_transcription_language(value)

class ProcessResponse(BaseModel):
    success: bool
    session_id: str
    title: str
    summary: str
    key_points: list[str]
    questions: list[str]
    transcript: str

class AskRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    question: str = Field(min_length=1, max_length=8000)

class AskResponse(BaseModel):
    success: bool
    answer: str

def normalize_documents(items):
    if not items:
        return []
    if isinstance(items, Document):
        return [items]
    if isinstance(items, str):
        return [Document(page_content=items)]
    return [i if isinstance(i, Document) else Document(page_content=str(i)) for i in items]

def to_list(text):
    if not text:
        return []
    if isinstance(text, list):
        return [str(i).strip() for i in text if str(i).strip()]
    return [x.strip() for x in str(text).splitlines() if x.strip()]

def cleanup_files(files):
    for f in files:
        try:
            Path(f).unlink(missing_ok=True)
        except Exception as e:
            logger.warning(f"Failed to remove {f}: {e}")

def remove_oldest_session():
    if len(sessions) > MAX_SESSIONS:
        sid = next(iter(sessions))
        sessions.pop(sid, None)
        clear_chat_memory(sid)

@app.get("/", include_in_schema=False)
async def serve_frontend():
    index = FRONTEND_DIR / "index.html"
    if not index.exists():
        raise HTTPException(404, "Frontend not found.")
    return FileResponse(index)

@app.get("/health")
def health():
    try:
        check_db_connection()
    except Exception as error:
        logger.warning("Health check failed (%s).", type(error).__name__)
        raise HTTPException(503, "Database is unavailable.") from error
    return {"status": "healthy"}

@app.get("/history")
def get_history(user_id: str = Depends(get_current_user)):
    if not user_id:
        raise HTTPException(401, "Not authenticated")
    return {"history": get_user_history(user_id)}

@app.get("/lesson/{session_id}")
def fetch_lesson(session_id: str, user_id: str = Depends(get_current_user)):
    if not user_id:
        raise HTTPException(401, "Not authenticated")
    session_id = session_id.strip()
    if not session_id:
        raise HTTPException(400, "Session ID is required.")
    lesson = get_lesson_by_id(session_id, user_id)
    if not lesson:
        raise HTTPException(404, "Lesson not found.")
    if session_id not in sessions:
        try:
            sessions[session_id] = {
                "reg_chain": load_reg_chain(session_id),
                "transcript": lesson["transcript"]
            }
        except Exception:
            try:
                sessions[session_id] = {
                    "reg_chain": build_reg_chain(
                        normalize_documents(lesson["transcript"]),
                        session_id
                    ),
                    "transcript": lesson["transcript"]
                }
            except Exception:
                logger.exception("Failed to load lesson chain.")
                raise HTTPException(500, "Failed to load lesson. Please try again.")
        remove_oldest_session()
    chat_messages = get_lesson_chat_messages(session_id, user_id)
    restore_chat_memory(session_id, chat_messages)
    lesson["chat_messages"] = chat_messages
    return lesson


@app.delete("/lesson/{session_id}/chat")
def clear_lesson_chat(session_id: str, user_id: str = Depends(get_current_user)):
    if not user_id:
        raise HTTPException(401, "Not authenticated.")
    session_id = session_id.strip()
    if not session_id:
        raise HTTPException(400, "Session ID is required.")
    if not get_lesson_by_id(session_id, user_id):
        raise HTTPException(404, "Lesson not found.")

    delete_lesson_chat_messages(session_id, user_id)
    clear_chat_memory(session_id)
    return {"success": True}

@app.post("/process", response_model=ProcessResponse)
async def process_video(payload: ProcessRequest, user_id: str = Depends(get_current_user)):
    if not user_id:
        raise HTTPException(401, "Not authenticated.")
    url = payload.url.strip()
    if not url:
        raise HTTPException(400, "A video URL is required.")
    validate_youtube_url(url)
    require_gemini_configuration()
    await acquire_processing_slot()

    chunks = []
    try:
        DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
        chunks = await asyncio.to_thread(process_audio_input, url)
        if not chunks:
            raise RuntimeError("No audio chunks generated.")

        docs = normalize_documents(
            await asyncio.to_thread(
                transcribe_chunks,
                chunks,
                language=payload.language,
            )
        )
        if not docs:
            raise RuntimeError("No transcript generated.")

        text = combine_transcript_text(docs).strip()
        if not text:
            raise RuntimeError("Transcript is empty.")

        sess_id = str(uuid.uuid4())

        materials, chain = await asyncio.gather(
            asyncio.to_thread(generate_lesson_materials, text),
            asyncio.to_thread(build_reg_chain, docs, sess_id)
        )
        summary = materials.summary.strip()
        title = materials.title.strip()
        keys = [f"{item.title}: {item.description}" for item in materials.key_points]
        qs = materials.questions

        await asyncio.to_thread(
            save_lesson,
            sess_id, user_id, str(title), str(summary),
            to_list(keys), to_list(qs), text
        )

        sessions[sess_id] = {"reg_chain": chain, "transcript": text}
        remove_oldest_session()

        return ProcessResponse(
            success=True,
            session_id=sess_id,
            title=str(title),
            summary=str(summary),
            key_points=to_list(keys),
            questions=to_list(qs),
            transcript=text
        )

    except HTTPException:
        raise
    except ValueError as error:
        logger.warning("Invalid video-processing configuration: %s", error)
        raise HTTPException(400, str(error)) from error
    except YouTubeDownloadError as error:
        logger.warning("YouTube access blocked: %s", error)
        raise HTTPException(429, str(error)) from error
    except Exception as error:
        logger.exception("PROCESS ERROR")
        provider_error = gemini_service_error(error)
        if provider_error:
            raise provider_error from error
        raise HTTPException(500, "Video processing failed. Please try again.")
    finally:
        cleanup_files(chunks)
        processing_slots.release()

@app.post("/process-document", response_model=ProcessResponse)
async def process_document(file: UploadFile = File(...), user_id: str = Depends(get_current_user)):
    if not user_id:
        raise HTTPException(401, "Not authenticated.")
    if not file.filename:
        raise HTTPException(400, "No file provided.")
    if Path(file.filename).suffix.lower() not in SUPPORTED_DOCUMENT_EXTENSIONS:
        raise HTTPException(
            400,
            "Unsupported file format. Please use PDF, DOCX, PPTX, TXT, or MD."
        )

    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
    path = DOWNLOADS_DIR / f"{uuid.uuid4().hex}_{Path(file.filename).name}"
    await acquire_processing_slot()

    try:
        with open(path, "wb") as buffer:
            total_bytes = 0
            while chunk := await file.read(1024 * 1024):
                total_bytes += len(chunk)
                if total_bytes > MAX_DOCUMENT_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail="File size exceeds the 50MB limit."
                    )
                buffer.write(chunk)

        docs = normalize_documents(await asyncio.to_thread(load_any_document, str(path)))
        if not docs:
            raise HTTPException(422, "No readable text was found in the document.")

        text = "\n\n".join(d.page_content for d in docs if d.page_content).strip()
        if not text:
            raise HTTPException(422, "No readable text was found in the document.")
        require_gemini_configuration()

        sess_id = str(uuid.uuid4())

        materials, chain = await asyncio.gather(
            asyncio.to_thread(generate_lesson_materials, text),
            asyncio.to_thread(build_reg_chain, docs, sess_id)
        )
        summary = materials.summary.strip()
        title = materials.title.strip()
        keys = [f"{item.title}: {item.description}" for item in materials.key_points]
        qs = materials.questions

        await asyncio.to_thread(
            save_lesson,
            sess_id, user_id, str(title), str(summary),
            to_list(keys), to_list(qs), text
        )

        sessions[sess_id] = {"reg_chain": chain, "transcript": text}
        remove_oldest_session()

        return ProcessResponse(
            success=True,
            session_id=sess_id,
            title=str(title),
            summary=str(summary),
            key_points=to_list(keys),
            questions=to_list(qs),
            transcript=text
        )

    except HTTPException:
        raise
    except InvalidDocumentError as error:
        logger.info("Rejected document upload (%s).", error)
        raise HTTPException(422, str(error)) from error
    except Exception as error:
        logger.exception("DOCUMENT ERROR")
        provider_error = gemini_service_error(error)
        if provider_error:
            raise provider_error from error
        raise HTTPException(500, "Document processing failed. Please try again.")
    finally:
        await file.close()
        cleanup_files([str(path)])
        processing_slots.release()

@app.post("/ask", response_model=AskResponse)
async def ask(payload: AskRequest, user_id: str = Depends(get_current_user)):
    if not user_id:
        raise HTTPException(401, "Not authenticated.")

    session_id = payload.session_id.strip()
    question = payload.question.strip()

    if not session_id:
        raise HTTPException(400, "Session ID is required.")
    if not question:
        raise HTTPException(400, "Question is required.")

    if not await asyncio.to_thread(get_lesson_by_id, session_id, user_id):
        raise HTTPException(404, "Lesson not found.")

    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, "Session not found.")

    try:
        await asyncio.to_thread(
            save_lesson_chat_message, session_id, user_id, "user", question
        )
        answer = await asyncio.to_thread(
            run_ask_question,
            session["reg_chain"],
            question,
            session_id
        )
        await asyncio.to_thread(
            save_lesson_chat_message, session_id, user_id, "assistant", str(answer)
        )
        return AskResponse(success=True, answer=str(answer))
    except Exception as e:
        logger.exception("Question answering failed.")
        provider_error = gemini_service_error(e)
        if provider_error:
            raise provider_error from e
        raise HTTPException(500, "Unable to answer this question right now.")

@app.post("/ask/stream")
async def ask_stream(payload: AskRequest, user_id: str = Depends(get_current_user)):
    if not user_id:
        raise HTTPException(401, "Not authenticated.")

    session_id = payload.session_id.strip()
    question = payload.question.strip()
    if not session_id:
        raise HTTPException(400, "Session ID is required.")
    if not question:
        raise HTTPException(400, "Question is required.")
    if not await asyncio.to_thread(get_lesson_by_id, session_id, user_id):
        raise HTTPException(404, "Lesson not found.")

    session = sessions.get(session_id)
    if not session:
        raise HTTPException(404, "Session not found.")

    await asyncio.to_thread(
        save_lesson_chat_message, session_id, user_id, "user", question
    )

    async def events():
        answer_parts = []
        try:
            async for chunk in stream_question(session["reg_chain"], question, session_id):
                answer_parts.append(chunk)
                yield f"data: {json.dumps({'chunk': chunk})}\n\n"
            await asyncio.to_thread(
                save_lesson_chat_message,
                session_id,
                user_id,
                "assistant",
                "".join(answer_parts),
            )
            yield "event: done\ndata: {}\n\n"
        except Exception as error:
            logger.exception("Streaming question answering failed.")
            provider_error = gemini_service_error(error)
            yield (
                "event: error\ndata: "
                + json.dumps({
                    "message": provider_error.detail if provider_error else "Unable to answer this question right now."
                })
                + "\n\n"
            )

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

if __name__ == "__main__":
    uvicorn.run("main:app", host="127.0.0.1", port=8000, reload=True)
