import json
import os
import mimetypes
import posixpath
from pathlib import Path
import re
import shutil
import time
import traceback
import threading
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional

from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from geoalchemy2.shape import from_shape, to_shape
from jose import jwt
from pydantic import BaseModel
from shapely.geometry import Point
from sqlalchemy import and_, bindparam, desc, func, or_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import Base, engine, get_db
from app.models import DirectMessage, Follow, Notification, Spot, SpotLike, SpotMedia, User
from app.schemas import (
    DMCreate,
    DMResponse,
    SpotResponse,
    TokenResponse,
    UserLogin,
    UserProfile,
    UserRegister,
)
import app.auth as auth_module
from app.auth import (
    create_access_token,
    get_current_user,
    get_password_hash,
    require_current_user,
    verify_password,
)


class PrivacyUpdate(BaseModel):
    is_private: bool


class FollowDecision(BaseModel):
    target_username: str
    action: str


class CommentCreate(BaseModel):
    content: str
    # The comment being replied to. Kept separate from the visible @mention
    # so notifications always reach the right account.
    reply_to_comment_id: Optional[uuid.UUID] = None


class CommentCountsRequest(BaseModel):
    spot_ids: List[uuid.UUID]


class SharedWithInviteCreate(BaseModel):
    username: str


class SharedWithDecision(BaseModel):
    action: str


class SharedWithStatusRequest(BaseModel):
    spot_ids: List[uuid.UUID]


class AccountDeleteRequest(BaseModel):
    password: str
    confirm_username: str


USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_]+$")


def validate_new_username(raw_username: str) -> str:
    raw_username = raw_username or ""
    if re.search(r"\s", raw_username):
        raise HTTPException(
            status_code=400,
            detail='User IDにスペースは使用できません。スペースの代わりに「_」を使用してください。',
        )

    username = raw_username.strip()
    if not username:
        raise HTTPException(status_code=400, detail="User IDを入力してください。")
    if len(username) > 50:
        raise HTTPException(status_code=400, detail="User IDは50文字以内で入力してください。")
    if not USERNAME_PATTERN.fullmatch(username):
        raise HTTPException(
            status_code=400,
            detail='User IDに使用できるのは半角英数字と「_」のみです。',
        )
    return username

def find_user_by_username_exact_ci(db: Session, raw_username: str) -> Optional[User]:
    """Case-insensitive exact username lookup.

    Do not use ILIKE for login/profile lookups because SQL treats '_' as
    a single-character wildcard. For example, 'OKEYA_RUI' could otherwise
    match an older account named 'OKEYA RUI'.
    """
    username = (raw_username or "").strip()
    if not username:
        return None
    return db.query(User).filter(func.lower(User.username) == username.lower()).first()


def _current_user_from_request(request: Request, db: Session) -> Optional[User]:
    # Only Bearer tokens authenticate API requests. Media cookies cannot change data.
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return None
    token = header.split(" ", 1)[1].strip()
    if not token:
        return None
    key, algorithm = authentication_key()
    try:
        payload = jwt.decode(token, key, algorithms=[algorithm],
                             options={"require_exp": True, "require_sub": True})
        if payload.get("purpose") or payload.get("aud"):
            return None
        return find_user_by_username_exact_ci(db, payload.get("sub", ""))
    except Exception:
        return None


def get_current_user(request: Request, db: Session = Depends(get_db)) -> Optional[User]:
    return _current_user_from_request(request, db)


def require_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    user = _current_user_from_request(request, db)
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="認証が必要です")
    return user



def migrate_social_features():
    """Add the friend's social columns/tables without deleting existing data."""
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS postgis;"))
            conn.execute(text("""
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS is_private BOOLEAN NOT NULL DEFAULT FALSE;
            """))
            conn.execute(text("""
                ALTER TABLE follows
                ADD COLUMN IF NOT EXISTS status VARCHAR(20) NOT NULL DEFAULT 'accepted';
            """))
            conn.execute(text("""
                UPDATE follows SET status = 'accepted' WHERE status IS NULL;
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS notifications (
                    id UUID PRIMARY KEY,
                    recipient_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    sender_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    type VARCHAR(50) NOT NULL,
                    message VARCHAR(255) NOT NULL,
                    is_read BOOLEAN NOT NULL DEFAULT FALSE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
            """))
            conn.execute(text("""
                CREATE INDEX IF NOT EXISTS idx_notifications_recipient_created
                ON notifications(recipient_id, created_at DESC);
            """))
            conn.execute(text("""
                CREATE INDEX IF NOT EXISTS idx_follows_status
                ON follows(status);
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS spot_comments (
                    id UUID PRIMARY KEY,
                    spot_id UUID NOT NULL REFERENCES spots(id) ON DELETE CASCADE,
                    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    content VARCHAR(500) NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
            """))
            conn.execute(text("""
                CREATE INDEX IF NOT EXISTS idx_spot_comments_spot_created
                ON spot_comments(spot_id, created_at);
            """))
            conn.execute(text("""
                CREATE INDEX IF NOT EXISTS idx_spot_comments_user
                ON spot_comments(user_id);
            """))
            # Existing posts/comments are preserved. Replies point to an existing
            # comment on the same post; deleting that parent only clears the link.
            conn.execute(text("""
                ALTER TABLE spot_comments ADD COLUMN IF NOT EXISTS reply_to_id UUID;
            """))
            conn.execute(text("""
                CREATE INDEX IF NOT EXISTS idx_spot_comments_reply_to_id
                ON spot_comments(reply_to_id) WHERE reply_to_id IS NOT NULL;
            """))
            conn.execute(text("""
                DO $$
                BEGIN
                    ALTER TABLE spot_comments ADD CONSTRAINT fk_spot_comments_reply_to_id
                    FOREIGN KEY (reply_to_id) REFERENCES spot_comments(id)
                    ON DELETE SET NULL;
                EXCEPTION WHEN duplicate_object THEN NULL;
                END $$;
            """))
            # Associate comment notifications with the exact comment that
            # produced them. Nullable for notifications created before this
            # deployment, and added without changing the existing ORM model.
            conn.execute(text("""
                ALTER TABLE notifications
                ADD COLUMN IF NOT EXISTS comment_id UUID;
            """))
            conn.execute(text("""
                CREATE INDEX IF NOT EXISTS idx_notifications_comment_id
                ON notifications(comment_id)
                WHERE comment_id IS NOT NULL;
            """))
            conn.execute(text("""
                DO $$
                BEGIN
                    ALTER TABLE notifications
                    ADD CONSTRAINT fk_notifications_comment_id
                    FOREIGN KEY (comment_id) REFERENCES spot_comments(id)
                    ON DELETE CASCADE;
                EXCEPTION WHEN duplicate_object THEN NULL;
                END $$;
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS shared_with_invites (
                    id UUID PRIMARY KEY,
                    spot_id UUID NOT NULL REFERENCES spots(id) ON DELETE CASCADE,
                    owner_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    invitee_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    status VARCHAR(20) NOT NULL DEFAULT 'pending',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    responded_at TIMESTAMPTZ,
                    UNIQUE(spot_id)
                );
            """))
            conn.execute(text("""
                CREATE INDEX IF NOT EXISTS idx_shared_with_invitee_status
                ON shared_with_invites(invitee_id, status, created_at DESC);
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS shared_with_contributions (
                    id UUID PRIMARY KEY,
                    spot_id UUID NOT NULL REFERENCES spots(id) ON DELETE CASCADE,
                    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    caption VARCHAR(500),
                    song_title VARCHAR(255),
                    song_url VARCHAR(1000),
                    filename VARCHAR(255),
                    content_type VARCHAR(120),
                    data BYTEA NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(spot_id)
                );
            """))
    except Exception as exc:
        print(f"[DB Migration Note] {exc}")


app = FastAPI(title="WITHLOG API")


def _background_db_setup():
    """Run DB maintenance without blocking Render from opening its web port."""
    for i in range(10):
        try:
            Base.metadata.create_all(bind=engine)
            migrate_social_features()
            print("Database connected successfully!", flush=True)
            return
        except Exception as exc:
            print(f"Waiting for database... ({i + 1}/10): {exc}", flush=True)
            time.sleep(2)


@app.on_event("startup")
def start_background_db_setup():
    threading.Thread(target=_background_db_setup, daemon=True).start()


# --- Privacy: all reads use the same ownership / accepted-follower policy. ---
MEDIA_COOKIE = "withlog_media_v1"
MEDIA_AUDIENCE = "withlog-media"
PRIVACY_VERSION = "privacy-v1"
NO_STORE = "private, no-store, max-age=0"
SAFE_MEDIA_TYPES = {
    "image/jpeg", "image/png", "image/gif", "image/webp", "image/avif",
    "video/mp4", "video/webm", "video/ogg", "video/quicktime",
}

def authentication_key():
    # The old auth module has a development fallback. Never trust that public key.
    key = getattr(auth_module, "SECRET_KEY", None) or os.getenv("SECRET_KEY", "")
    weak_keys = {
        "your-secret-travel-log-super-key-2026",
        "travel-log-production-secret-2026",
    }
    if not isinstance(key, str) or len(key.strip()) < 32 or key in weak_keys:
        raise HTTPException(
            status_code=503,
            detail="安全な認証のため、RenderのEnvironmentに32文字以上のランダムなSECRET_KEYを設定してください。",
        )
    return key, getattr(auth_module, "ALGORITHM", "HS256")

def can_view_user_posts(author: Optional[User], viewer: Optional[User], db: Session) -> bool:
    if author is None:
        return False
    if viewer and viewer.id == author.id:
        return True
    if author.is_private is False:
        return True
    if viewer is None:
        return False
    return db.query(Follow.id).filter(
        Follow.follower_id == viewer.id,
        Follow.following_id == author.id,
        Follow.status == "accepted",
    ).first() is not None

DAILY_WITH_RE = re.compile(r"\[\[WITH_DAILY:(\d{4}-\d{2}-\d{2}):[^\]]+\]\]")

def _daily_with_day_from_memo(memo: Optional[str]) -> Optional[str]:
    match = DAILY_WITH_RE.search(memo or "")
    return match.group(1) if match else None

def _viewer_has_daily_with_day(day_key: str, viewer: Optional[User], db: Session) -> bool:
    if not viewer or not day_key:
        return False
    marker_prefix = f"[[WITH_DAILY:{day_key}:"
    return db.query(Spot.id).filter(
        Spot.user_id == viewer.id,
        Spot.memo.isnot(None),
        Spot.memo.like(f"%{marker_prefix}%"),
        Spot.visited_at <= func.now(),
    ).first() is not None

def _daily_with_locked_for_viewer(spot: Spot, viewer: Optional[User], db: Session) -> bool:
    day_key = _daily_with_day_from_memo(spot.memo)
    if not day_key:
        return False
    if viewer and spot.user_id == viewer.id:
        return False
    return not _viewer_has_daily_with_day(day_key, viewer, db)

def _spot_is_published(spot: Spot) -> bool:
    """Return True once the post's publication time has arrived."""
    if not spot.visited_at:
        return True
    publish_at = spot.visited_at
    if publish_at.tzinfo is None:
        publish_at = publish_at.replace(tzinfo=timezone.utc)
    return publish_at <= datetime.now(timezone.utc)

def can_view_spot(spot: Optional[Spot], viewer: Optional[User], db: Session) -> bool:
    if spot is None:
        return False
    # A scheduled post stays private until its publication time. The author may
    # still access its media by direct authenticated URL while preparing it.
    if not _spot_is_published(spot):
        return bool(viewer and spot.user_id == viewer.id)
    # Keep historical guest posts public; new posts require normal profile access.
    if spot.user_id is not None and not can_view_user_posts(spot.author, viewer, db):
        return False
    # TODAY'S WITH is reveal-after-post: another user's media/comments/likes stay
    # inaccessible until the viewer has published their own TODAY'S WITH that day.
    if _daily_with_locked_for_viewer(spot, viewer, db):
        return False
    return True

def visible_spots_query(db: Session, viewer: Optional[User]):
    allowed = [Spot.user_id.is_(None), Spot.author.has(User.is_private.is_(False))]
    if viewer:
        accepted = db.query(Follow.id).filter(
            Follow.following_id == Spot.user_id,
            Follow.follower_id == viewer.id,
            Follow.status == "accepted",
        ).exists()
        allowed.extend([Spot.user_id == viewer.id, accepted])
    # visited_at doubles as the publication time. Future rows are scheduled
    # posts and must not appear in any feed until PostgreSQL's clock reaches it.
    return db.query(Spot).filter(or_(*allowed), Spot.visited_at <= func.now())

def protected_media_url(spot: Spot):
    # A versioned, access-checked URL also avoids earlier public image-cache entries.
    return f"/media/{spot.id}?v={PRIVACY_VERSION}" if spot.media_url else None

def _lock_user(db: Session, user_id):
    return db.query(User).filter(User.id == user_id).with_for_update().populate_existing().one()

def _clear_request_notifications(db: Session, owner_id, requester_id):
    db.query(Notification).filter(
        Notification.recipient_id == owner_id,
        Notification.sender_id == requester_id,
        Notification.type == "follow_request",
    ).delete(synchronize_session=False)

def set_media_cookie(response: Response, request: Request, user: User, access_token: str):
    key, algorithm = authentication_key()
    payload = jwt.decode(access_token, key, algorithms=[algorithm],
                         options={"require_exp": True, "require_sub": True})
    # Separate, read-only token. It is never accepted as an API Bearer token.
    now = int(time.time())
    expires = min(int(payload["exp"]), now + 8 * 3600)
    media_token = jwt.encode({
        "sub": str(user.id), "aud": MEDIA_AUDIENCE, "purpose": MEDIA_AUDIENCE,
        "iat": now, "exp": expires,
    }, key, algorithm=algorithm)
    response.set_cookie(
        MEDIA_COOKIE, media_token, max_age=max(1, expires-now), path="/",
        httponly=True, samesite="lax",
        secure=bool(os.getenv("RENDER")) or request.url.scheme == "https",
    )

def media_current_user(request: Request, db: Session) -> Optional[User]:
    if request.headers.get("Authorization"):
        return _current_user_from_request(request, db)
    token = request.cookies.get(MEDIA_COOKIE)
    if not token:
        return None
    key, algorithm = authentication_key()
    try:
        payload = jwt.decode(token, key, algorithms=[algorithm], audience=MEDIA_AUDIENCE,
                             options={"require_exp": True, "require_sub": True})
        if payload.get("purpose") != MEDIA_AUDIENCE:
            return None
        return db.query(User).filter(User.id == uuid.UUID(payload["sub"])).first()
    except Exception:
        return None

def safe_media_headers(content_type):
    headers = {
        "Cache-Control": NO_STORE, "Vary": "Cookie, Authorization",
        "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox",
    }
    if content_type not in SAFE_MEDIA_TYPES:
        headers["Content-Disposition"] = "attachment"
    return headers

def local_upload_path(media_url: str):
    # Resolve against a fixed directory; do not allow traversal or arbitrary files.
    prefix = "/static/uploads/"
    clean = "/" + (media_url or "").lstrip("/")
    if not clean.startswith(prefix) or "?" in clean or "#" in clean:
        return None
    base = Path(upload_dir).resolve()
    candidate = (base / clean[len(prefix):]).resolve()
    try:
        candidate.relative_to(base)
    except ValueError:
        return None
    return candidate if candidate.is_file() else None

def legacy_upload_response(path: str, scope):
    request = Request(scope)
    relative = posixpath.normpath(path.replace("\\", "/"))
    url = "/static/" + relative
    candidate = local_upload_path(url)
    if candidate is None:
        raise HTTPException(status_code=404, detail="Media not found")
    with Session(engine) as db:
        viewer = media_current_user(request, db)
        matches = db.query(Spot).filter(Spot.media_url.in_([url, url.lstrip("/")])).all()
        if matches:
            if not all(can_view_spot(spot, viewer, db) for spot in matches):
                raise HTTPException(status_code=404, detail="Media not found")
        else:
            # Profile photos/covers are public. Unreferenced uploads are denied.
            is_profile = db.query(User.id).filter(or_(
                User.avatar_url == url, User.cover_url == url,
            )).first() is not None
            if not is_profile:
                raise HTTPException(status_code=404, detail="Media not found")
    ctype = mimetypes.guess_type(str(candidate))[0] or "application/octet-stream"
    return FileResponse(candidate, media_type=ctype if ctype in SAFE_MEDIA_TYPES else "application/octet-stream",
                        headers=safe_media_headers(ctype))

class ProtectedStaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        normalized = posixpath.normpath(path.replace("\\", "/"))
        if normalized == "uploads" or normalized.startswith("uploads/"):
            return await run_in_threadpool(legacy_upload_response, normalized, scope)
        return await super().get_response(path, scope)

@app.middleware("http")
async def privacy_response_headers(request: Request, call_next):
    response = await call_next(request)
    # Never share authenticated feed data, private images, or HTML between users.
    path = request.url.path
    if not path.startswith("/static/") or "/uploads/" in path or path.endswith(".html"):
        response.headers["Cache-Control"] = NO_STORE
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        values = {v.strip() for v in response.headers.get("Vary", "").split(",") if v.strip()}
        response.headers["Vary"] = ", ".join(sorted(values | {"Cookie", "Authorization"}))
    response.headers["X-Withlog-Privacy-Version"] = PRIVACY_VERSION
    return response

@app.post("/auth/media-session")
def refresh_media_session(request: Request, response: Response,
                          current_user: User = Depends(require_current_user)):
    set_media_cookie(response, request, current_user,
                     request.headers["Authorization"].split(" ", 1)[1].strip())
    return {"status": "ok"}

@app.post("/auth/logout")
def logout_media_session(response: Response):
    # Deletes only the host's read-only media cookie; does not accept it for API writes.
    response.delete_cookie(MEDIA_COOKIE, path="/", httponly=True, samesite="lax")
    return {"status": "ok"}


upload_dir = "static/uploads"
os.makedirs(upload_dir, exist_ok=True)
app.mount("/static", ProtectedStaticFiles(directory="static"), name="static")


@app.get("/")
def serve_ui():
    # Never store the main HTML in browser or intermediary caches.
    return FileResponse(
        "static/index.html",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


def accepted_follow_filter():
    return Follow.status == "accepted"


def build_user_profile(target_user: User, current_user: Optional[User], db: Session) -> UserProfile:
    followers_count = db.query(Follow).filter(
        Follow.following_id == target_user.id,
        accepted_follow_filter(),
    ).count()
    following_count = db.query(Follow).filter(
        Follow.follower_id == target_user.id,
        accepted_follow_filter(),
    ).count()

    is_following = False
    if current_user:
        is_following = db.query(Follow).filter(
            Follow.follower_id == current_user.id,
            Follow.following_id == target_user.id,
            accepted_follow_filter(),
        ).first() is not None

    return UserProfile(
        id=target_user.id,
        username=target_user.username,
        display_name=target_user.display_name or target_user.username,
        bio=target_user.bio,
        avatar_url=target_user.avatar_url,
        cover_url=target_user.cover_url,
        followers_count=followers_count,
        following_count=following_count,
        is_following=is_following,
    )


def build_extended_profile(target_user: User, current_user: Optional[User], db: Session) -> dict:
    followers_count = db.query(Follow).filter(
        Follow.following_id == target_user.id,
        accepted_follow_filter(),
    ).count()
    following_count = db.query(Follow).filter(
        Follow.follower_id == target_user.id,
        accepted_follow_filter(),
    ).count()

    follow_status = "none"
    if current_user and current_user.id != target_user.id:
        relation = db.query(Follow).filter(
            Follow.follower_id == current_user.id,
            Follow.following_id == target_user.id,
        ).first()
        if relation:
            follow_status = "following" if relation.status == "accepted" else "pending"

    return {
        "id": str(target_user.id),
        "username": target_user.username,
        "display_name": target_user.display_name or target_user.username,
        "bio": target_user.bio,
        "avatar_url": target_user.avatar_url,
        "cover_url": target_user.cover_url,
        "followers_count": followers_count,
        "following_count": following_count,
        "is_following": follow_status == "following",
        "follow_status": follow_status,
        "is_private": bool(target_user.is_private),
        "can_view_posts": can_view_user_posts(target_user, current_user, db),
    }


def add_notification(
    db: Session,
    recipient_id,
    sender_id,
    notification_type: str,
    message: str,
    *,
    comment_id: Optional[uuid.UUID] = None,
):
    if recipient_id == sender_id:
        return
    if comment_id is not None:
        # Use SQL for the new nullable column so the rest of the application
        # can continue using its existing Notification ORM model unchanged.
        db.execute(text("""
            INSERT INTO notifications (id, recipient_id, sender_id, type, message, comment_id)
            VALUES (:id, :recipient_id, :sender_id, :type, :message, :comment_id)
        """), {
            "id": uuid.uuid4(),
            "recipient_id": recipient_id,
            "sender_id": sender_id,
            "type": notification_type,
            "message": message[:255],
            "comment_id": comment_id,
        })
        return
    db.add(
        Notification(
            recipient_id=recipient_id,
            sender_id=sender_id,
            type=notification_type,
            message=message[:255],
        )
    )


# --- Authentication & profile ---

@app.post("/auth/register", response_model=TokenResponse)
def register(user_in: UserRegister, request: Request, response: Response, db: Session = Depends(get_db)):
    authentication_key()
    username = validate_new_username(user_in.username)

    # User ID is unique regardless of upper/lower case.
    existing_user = db.query(User).filter(func.lower(User.username) == username.lower()).first()
    if existing_user:
        raise HTTPException(
            status_code=400,
            detail="このUser IDはすでに使用されています。別のIDを入力してください。",
        )

    if db.query(User).filter(User.email == user_in.email).first():
        raise HTTPException(status_code=400, detail="このメールアドレスは既に使われています")

    user = User(
        username=username,
        display_name=(user_in.display_name or username).strip(),
        email=user_in.email,
        hashed_password=get_password_hash(user_in.password),
        is_private=False,
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=400,
            detail="このUser IDまたはメールアドレスはすでに使用されています。",
        )
    db.refresh(user)

    token = create_access_token(data={"sub": user.username})
    set_media_cookie(response, request, user, token)
    return TokenResponse(access_token=token, user=build_user_profile(user, user, db))


@app.post("/auth/login", response_model=TokenResponse)
def login(user_in: UserLogin, request: Request, response: Response, db: Session = Depends(get_db)):
    authentication_key()
    username = user_in.username.strip()
    user = find_user_by_username_exact_ci(db, username)
    if not user or not verify_password(user_in.password, user.hashed_password):
        raise HTTPException(status_code=400, detail="IDまたはパスワードが正しくありません")

    token = create_access_token(data={"sub": user.username})
    set_media_cookie(response, request, user, token)
    return TokenResponse(access_token=token, user=build_user_profile(user, user, db))


@app.get("/auth/me", response_model=UserProfile)
def get_me(request: Request, response: Response,
           current_user: User = Depends(require_current_user), db: Session = Depends(get_db)):
    set_media_cookie(response, request, current_user,
                     request.headers["Authorization"].split(" ", 1)[1].strip())
    return build_user_profile(current_user, current_user, db)


@app.get("/users/search", response_model=List[UserProfile])
def search_users(
    q: str,
    current_user: Optional[User] = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    query_str = f"%{q.strip().lstrip('@')}%"
    users = db.query(User).filter(
        or_(User.username.ilike(query_str), User.display_name.ilike(query_str))
    ).limit(10).all()
    return [build_user_profile(u, current_user, db) for u in users]


@app.get("/users/privacy")
def get_privacy(current_user: User = Depends(require_current_user)):
    return {"is_private": bool(current_user.is_private)}


@app.post("/users/privacy")
def update_privacy(
    payload: PrivacyUpdate,
    current_user: User = Depends(require_current_user),
    db: Session = Depends(get_db),
):
    owner = _lock_user(db, current_user.id)
    owner.is_private = payload.is_private
    approved = 0
    if not payload.is_private:
        # Public mode accepts pending requests; tell the owner in the confirmation UI.
        pending = db.query(Follow).filter(
            Follow.following_id == owner.id, Follow.status == "pending",
        ).with_for_update().all()
        for relation in pending:
            relation.status = "accepted"
            _clear_request_notifications(db, owner.id, relation.follower_id)
            add_notification(db, relation.follower_id, owner.id, "follow_accepted",
                             f"@{owner.username} さんのフォローが承認されました。")
        approved = len(pending)
    db.commit()
    return {"status": "ok", "is_private": bool(owner.is_private),
            "accepted_pending_count": approved}


@app.get("/users/{username}")
def get_user_profile(
    username: str,
    current_user: Optional[User] = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    clean = username.strip()
    user = find_user_by_username_exact_ci(db, clean)
    if not user:
        raise HTTPException(status_code=404, detail="ユーザーが見つかりません")
    return build_extended_profile(user, current_user, db)


PROFILE_IMAGE_TYPES = {
    "image/jpeg", "image/png", "image/webp", "image/gif", "image/avif",
}
PROFILE_IMAGE_MAX_BYTES = 10 * 1024 * 1024


def ensure_profile_media_table(db: Session):
    # Keep profile media in PostgreSQL so Render deploys/restarts cannot erase it.
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS user_profile_media (
            user_id UUID PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            avatar_content BYTEA,
            avatar_content_type VARCHAR(100),
            cover_content BYTEA,
            cover_content_type VARCHAR(100),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
    """))


async def read_profile_image(upload: UploadFile, label: str):
    content_type = (upload.content_type or "").lower().strip()
    if content_type not in PROFILE_IMAGE_TYPES:
        raise HTTPException(status_code=400, detail=f"{label}はJPEG・PNG・WebP・GIF・AVIF画像を選択してください")
    data = await upload.read(PROFILE_IMAGE_MAX_BYTES + 1)
    if not data:
        raise HTTPException(status_code=400, detail=f"{label}の画像データが空です")
    if len(data) > PROFILE_IMAGE_MAX_BYTES:
        raise HTTPException(status_code=400, detail=f"{label}は10MB以下の画像を選択してください")
    return data, content_type


@app.get("/profile-media/{username}/{kind}")
def get_profile_media(
    username: str,
    kind: str,
    db: Session = Depends(get_db),
):
    if kind not in {"avatar", "cover"}:
        raise HTTPException(status_code=404, detail="Profile image not found")

    user = find_user_by_username_exact_ci(db, username.strip())
    if not user:
        raise HTTPException(status_code=404, detail="Profile image not found")

    ensure_profile_media_table(db)
    if kind == "avatar":
        row = db.execute(text("""
            SELECT avatar_content AS content, avatar_content_type AS content_type
            FROM user_profile_media
            WHERE user_id = :user_id
        """), {"user_id": user.id}).mappings().first()
    else:
        row = db.execute(text("""
            SELECT cover_content AS content, cover_content_type AS content_type
            FROM user_profile_media
            WHERE user_id = :user_id
        """), {"user_id": user.id}).mappings().first()

    if not row or row["content"] is None:
        raise HTTPException(status_code=404, detail="Profile image not found")

    content_type = (row["content_type"] or "application/octet-stream").lower()
    if content_type not in PROFILE_IMAGE_TYPES:
        content_type = "application/octet-stream"
    return Response(
        content=bytes(row["content"]),
        media_type=content_type,
        headers={
            "Cache-Control": "public, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.post("/users/profile", response_model=UserProfile)
async def update_profile(
    display_name: Optional[str] = Form(None),
    bio: Optional[str] = Form(None),
    avatar: Optional[UploadFile] = File(None),
    cover: Optional[UploadFile] = File(None),
    current_user: User = Depends(require_current_user),
    db: Session = Depends(get_db),
):
    if display_name is not None:
        current_user.display_name = display_name.strip()
    if bio is not None:
        current_user.bio = bio.strip()

    ensure_profile_media_table(db)
    version = str(int(time.time() * 1000))

    if avatar and avatar.filename:
        avatar_data, avatar_type = await read_profile_image(avatar, "アイコン")
        db.execute(text("""
            INSERT INTO user_profile_media (user_id, avatar_content, avatar_content_type, updated_at)
            VALUES (:user_id, :content, :content_type, CURRENT_TIMESTAMP)
            ON CONFLICT (user_id) DO UPDATE SET
                avatar_content = EXCLUDED.avatar_content,
                avatar_content_type = EXCLUDED.avatar_content_type,
                updated_at = CURRENT_TIMESTAMP
        """), {
            "user_id": current_user.id,
            "content": avatar_data,
            "content_type": avatar_type,
        })
        current_user.avatar_url = f"/profile-media/{current_user.username}/avatar?v={version}"

    if cover and cover.filename:
        cover_data, cover_type = await read_profile_image(cover, "背景画像")
        db.execute(text("""
            INSERT INTO user_profile_media (user_id, cover_content, cover_content_type, updated_at)
            VALUES (:user_id, :content, :content_type, CURRENT_TIMESTAMP)
            ON CONFLICT (user_id) DO UPDATE SET
                cover_content = EXCLUDED.cover_content,
                cover_content_type = EXCLUDED.cover_content_type,
                updated_at = CURRENT_TIMESTAMP
        """), {
            "user_id": current_user.id,
            "content": cover_data,
            "content_type": cover_type,
        })
        current_user.cover_url = f"/profile-media/{current_user.username}/cover?v={version}"

    db.commit()
    db.refresh(current_user)
    return build_user_profile(current_user, current_user, db)


@app.delete("/users/me/account")
def delete_my_account(
    payload: AccountDeleteRequest,
    response: Response,
    current_user: User = Depends(require_current_user),
    db: Session = Depends(get_db),
):
    """Permanently delete the signed-in account and all account-owned data.

    Database records are removed through PostgreSQL foreign-key ON DELETE CASCADE
    rules (posts/media, comments, likes, follows, notifications and DMs). Legacy
    files stored under static/uploads are removed on a best-effort basis after the
    database commit.
    """
    password = payload.password or ""
    confirm_username = (payload.confirm_username or "").strip()
    if confirm_username != current_user.username:
        raise HTTPException(status_code=400, detail="確認用のユーザーIDが一致しません")
    if not verify_password(password, current_user.hashed_password):
        raise HTTPException(status_code=400, detail="パスワードが正しくありません")

    # Collect legacy local files before deleting their database references.
    local_files = set()
    for url in (current_user.avatar_url, current_user.cover_url):
        candidate = local_upload_path(url) if url else None
        if candidate is not None:
            local_files.add(candidate)

    # Current builds include the user UUID in profile filenames. Also sweep older
    # replaced avatars/covers for this account that may no longer be referenced.
    upload_base = Path(upload_dir).resolve()
    for pattern in (f"avatar_{current_user.id}_*", f"cover_{current_user.id}_*"):
        for candidate in upload_base.glob(pattern):
            if candidate.is_file():
                local_files.add(candidate.resolve())

    legacy_media_urls = db.query(Spot.media_url).filter(
        Spot.user_id == current_user.id,
        Spot.media_url.like("/static/uploads/%"),
    ).all()
    for (url,) in legacy_media_urls:
        candidate = local_upload_path(url) if url else None
        if candidate is not None:
            local_files.add(candidate)

    user_id = current_user.id
    try:
        # Use a direct DELETE so the database, not partial ORM relationships, is
        # the single source of truth for cascading deletion.
        result = db.execute(text("DELETE FROM users WHERE id = :user_id"), {"user_id": user_id})
        if result.rowcount != 1:
            db.rollback()
            raise HTTPException(status_code=404, detail="アカウントが見つかりません")
        db.commit()
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        raise HTTPException(status_code=500, detail="アカウントを削除できませんでした。時間をおいてもう一度お試しください")

    for path in local_files:
        try:
            path.unlink(missing_ok=True)
        except Exception:
            # After the DB deletion, ProtectedStaticFiles no longer serves
            # unreferenced uploads, even if filesystem cleanup fails.
            pass

    response.delete_cookie(MEDIA_COOKIE, path="/", httponly=True, samesite="lax")
    return {"status": "deleted"}


# --- Following / private accounts / friend requests ---

@app.post("/users/{username}/follow")
def toggle_follow(username: str, current_user: User = Depends(require_current_user),
                  db: Session = Depends(get_db)):
    target = find_user_by_username_exact_ci(db, username)
    if not target:
        raise HTTPException(status_code=404, detail="ユーザーが見つかりません")
    if target.id == current_user.id:
        raise HTTPException(status_code=400, detail="自分自身はフォローできません")
    target = _lock_user(db, target.id)
    existing = db.query(Follow).filter(
        Follow.follower_id == current_user.id, Follow.following_id == target.id,
    ).with_for_update().first()
    if existing:
        db.delete(existing)
        _clear_request_notifications(db, target.id, current_user.id)
        db.commit()
        return {"following": False, "follow_status": "none"}
    pending = bool(target.is_private)
    db.add(Follow(follower_id=current_user.id, following_id=target.id,
                  status="pending" if pending else "accepted"))
    _clear_request_notifications(db, target.id, current_user.id)
    add_notification(db, target.id, current_user.id,
                     "follow_request" if pending else "follow",
                     f"@{current_user.username} さんからフォロー申請が届きました。" if pending
                     else f"@{current_user.username} さんにフォローされました。")
    db.commit()
    return {"following": not pending, "follow_status": "pending" if pending else "following"}


@app.get("/friends/outgoing-requests")
def get_outgoing_requests(
    current_user: User = Depends(require_current_user),
    db: Session = Depends(get_db),
):
    reqs = db.query(Follow).filter(
        Follow.follower_id == current_user.id,
        Follow.status == "pending",
    ).all()
    ids = [r.following_id for r in reqs]
    users = db.query(User).filter(User.id.in_(ids)).all() if ids else []
    return [
        {
            "id": str(u.id),
            "username": u.username,
            "display_name": u.display_name or u.username,
            "avatar_url": u.avatar_url,
        }
        for u in users
    ]


@app.get("/friends/incoming-requests")
def get_incoming_requests(
    current_user: User = Depends(require_current_user),
    db: Session = Depends(get_db),
):
    reqs = db.query(Follow).filter(
        Follow.following_id == current_user.id,
        Follow.status == "pending",
    ).all()
    ids = [r.follower_id for r in reqs]
    users = db.query(User).filter(User.id.in_(ids)).all() if ids else []
    return [
        {
            "id": str(u.id),
            "username": u.username,
            "display_name": u.display_name or u.username,
            "avatar_url": u.avatar_url,
        }
        for u in users
    ]


@app.post("/friends/decision")
def handle_follow_decision(payload: FollowDecision,
                           current_user: User = Depends(require_current_user),
                           db: Session = Depends(get_db)):
    action = payload.action.strip().lower()
    if action not in {"accept", "decline", "reject"}:
        raise HTTPException(status_code=400, detail="action は accept または decline を指定してください")
    owner = _lock_user(db, current_user.id)
    sender = find_user_by_username_exact_ci(db, payload.target_username)
    if not sender:
        raise HTTPException(status_code=404, detail="ユーザーが見つかりません")
    relation = db.query(Follow).filter(
        Follow.follower_id == sender.id, Follow.following_id == owner.id,
        Follow.status == "pending",
    ).with_for_update().first()
    if not relation:
        raise HTTPException(status_code=404, detail="対象のフォロー申請は取り消されたか、すでに処理されています")
    _clear_request_notifications(db, owner.id, sender.id)
    if action == "accept":
        relation.status = "accepted"
        add_notification(db, sender.id, owner.id, "follow_accepted",
                         f"@{owner.username} さんへのフォロー申請が承認されました。")
        result = "accepted"
    else:
        db.delete(relation)
        result = "declined"
    db.commit()
    return {"status": result}

@app.delete("/users/me/followers/{username}")
def remove_follower(username: str, current_user: User = Depends(require_current_user),
                    db: Session = Depends(get_db)):
    owner = _lock_user(db, current_user.id)
    follower = find_user_by_username_exact_ci(db, username)
    if not follower:
        raise HTTPException(status_code=404, detail="ユーザーが見つかりません")
    relation = db.query(Follow).filter(
        Follow.following_id == owner.id, Follow.follower_id == follower.id,
    ).with_for_update().first()
    if relation:
        db.delete(relation)
        _clear_request_notifications(db, owner.id, follower.id)
    db.commit()
    return {"status": "removed"}


@app.get("/api/users/{user_id}/followers")
def get_followers(user_id: str, current_user: Optional[User] = Depends(get_current_user), db: Session = Depends(get_db)):
    clean = user_id.strip()
    try:
        target = db.query(User).filter(User.id == uuid.UUID(clean)).first()
    except ValueError:
        target = find_user_by_username_exact_ci(db, clean)
    if not target:
        raise HTTPException(status_code=404, detail="ユーザーが見つかりません")

    if not can_view_user_posts(target, current_user, db):
        raise HTTPException(status_code=403, detail="非公開アカウントのため、承認されたフォロワーのみ閲覧できます")
    follows = db.query(Follow).filter(
        Follow.following_id == target.id,
        Follow.status == "accepted",
    ).all()
    ids = [f.follower_id for f in follows]
    users = db.query(User).filter(User.id.in_(ids)).all() if ids else []
    return [
        {
            "id": str(u.id),
            "username": u.username,
            "display_name": u.display_name or u.username,
            "avatar_url": u.avatar_url,
            "is_private": bool(u.is_private),
        }
        for u in users
    ]


@app.get("/api/users/{user_id}/following")
def get_following(user_id: str, current_user: Optional[User] = Depends(get_current_user), db: Session = Depends(get_db)):
    clean = user_id.strip()
    try:
        target = db.query(User).filter(User.id == uuid.UUID(clean)).first()
    except ValueError:
        target = find_user_by_username_exact_ci(db, clean)
    if not target:
        raise HTTPException(status_code=404, detail="ユーザーが見つかりません")

    if not can_view_user_posts(target, current_user, db):
        raise HTTPException(status_code=403, detail="非公開アカウントのため、承認されたフォロワーのみ閲覧できます")
    follows = db.query(Follow).filter(
        Follow.follower_id == target.id,
        Follow.status == "accepted",
    ).all()
    ids = [f.following_id for f in follows]
    users = db.query(User).filter(User.id.in_(ids)).all() if ids else []
    return [
        {
            "id": str(u.id),
            "username": u.username,
            "display_name": u.display_name or u.username,
            "avatar_url": u.avatar_url,
            "is_private": bool(u.is_private),
        }
        for u in users
    ]


@app.get("/users/following/stories")
def get_following_stories(
    current_user: Optional[User] = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not current_user:
        return []

    follows = db.query(Follow).filter(
        Follow.follower_id == current_user.id,
        Follow.status == "accepted",
    ).all()
    ids = [f.following_id for f in follows]
    if not ids:
        return []

    users = db.query(User).filter(User.id.in_(ids)).all()
    # Return the *latest published* timestamp, not just whether the account has
    # ever posted. One grouped query also keeps frequent follower-bar refreshes
    # inexpensive when the user follows many accounts.
    recent_rows = db.query(
        Spot.user_id, func.max(Spot.visited_at)
    ).filter(
        Spot.user_id.in_(ids),
        Spot.visited_at <= func.now(),
    ).group_by(Spot.user_id).all()
    last_published = {user_id: published_at for user_id, published_at in recent_rows}
    now_utc = datetime.now(timezone.utc)
    result = []
    for user in users:
        published_at = last_published.get(user.id)
        if published_at and published_at.tzinfo is None:
            published_at = published_at.replace(tzinfo=timezone.utc)
        result.append(
            {
                "id": str(user.id),
                "username": user.username,
                "display_name": user.display_name or user.username,
                "avatar_url": user.avatar_url,
                "latest_spot_at": published_at.isoformat() if published_at else None,
                "has_recent_spot": bool(published_at and now_utc - timedelta(hours=24) <= published_at <= now_utc),
            }
        )
    return result


# --- Persistent post media (PostgreSQL BYTEA) ---

@app.api_route("/media/{spot_id}", methods=["GET", "HEAD"])
def serve_spot_media(spot_id: uuid.UUID, request: Request, db: Session = Depends(get_db)):
    viewer = media_current_user(request, db)
    spot = db.query(Spot).filter(Spot.id == spot_id).first()
    if not can_view_spot(spot, viewer, db):
        raise HTTPException(status_code=404, detail="Media not found")
    media = db.query(SpotMedia).filter(SpotMedia.spot_id == spot_id).first()
    if media is None:
        candidate = local_upload_path(spot.media_url)
        if candidate is None:
            raise HTTPException(status_code=404, detail="Media not found")
        ctype = mimetypes.guess_type(str(candidate))[0] or "application/octet-stream"
        return FileResponse(candidate,
                            media_type=ctype if ctype in SAFE_MEDIA_TYPES else "application/octet-stream",
                            headers=safe_media_headers(ctype))
    data = bytes(media.data)
    ctype = (media.content_type or "application/octet-stream").split(";", 1)[0].lower()
    headers = safe_media_headers(ctype)
    headers["Accept-Ranges"] = "bytes"
    start, end, response_status = 0, len(data) - 1, 200
    # Single byte ranges support seeking without bypassing the access check above.
    byte_range = request.headers.get("Range")
    if byte_range and request.method == "GET" and not request.headers.get("If-Range"):
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", byte_range)
        if not match or not any(match.groups()) or not data:
            return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{len(data)}"})
        left, right = match.groups()
        if left:
            start = int(left)
            end = min(int(right), len(data)-1) if right else len(data)-1
        else:
            length = int(right)
            if length == 0:
                return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{len(data)}"})
            start = max(0, len(data)-length)
        if start > end or start >= len(data):
            return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{len(data)}"})
        response_status = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
    headers["Content-Length"] = str(max(0, end-start+1))
    return Response(content=b"" if request.method == "HEAD" else data[start:end+1],
                    status_code=response_status,
                    media_type=ctype if ctype in SAFE_MEDIA_TYPES else "application/octet-stream",
                    headers=headers)


# --- Spots & likes ---

@app.post("/spots/upload", response_model=SpotResponse)
async def create_spot(
    name: str = Form(""),
    latitude: Optional[float] = Form(None),
    longitude: Optional[float] = Form(None),
    memo: Optional[str] = Form(None),
    visited_at: Optional[datetime] = Form(None),
    rating: Optional[int] = Form(None),
    file: Optional[UploadFile] = File(None),
    current_user: User = Depends(require_current_user),
    db: Session = Depends(get_db),
):
    media_url = None
    media_type = None
    media_bytes = None
    media_filename = None
    media_content_type = None

    if file and file.filename:
        media_bytes = await file.read()
        if not media_bytes:
            raise HTTPException(status_code=400, detail="アップロードされたファイルが空です")
        media_filename = os.path.basename(file.filename)
        media_content_type = file.content_type or "application/octet-stream"
        media_type = "video" if media_content_type.startswith("video") else "image"

    # Location is optional. Keep a neutral geometry value for the existing DB schema,
    # but do not expose a map link unless the user selected a real location.
    has_location = latitude is not None and longitude is not None
    if has_location:
        if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
            raise HTTPException(status_code=400, detail="緯度または経度が正しくありません")
        google_url = f"https://www.google.com/maps/search/?api=1&query={latitude},{longitude}"
        point = Point(longitude, latitude)
    else:
        google_url = ""
        point = Point(0.0, 0.0)
    wkb_geom = from_shape(point, srid=4326)

    # The existing visited_at column is also the publication timestamp. This
    # keeps scheduled posting backward-compatible and avoids a risky DB migration.
    now_utc = datetime.now(timezone.utc)
    publish_at = visited_at or now_utc
    if publish_at.tzinfo is None:
        publish_at = publish_at.replace(tzinfo=timezone.utc)
    # Times within 30 seconds of now are treated as an immediate post.
    is_scheduled = publish_at > now_utc + timedelta(seconds=30)
    if not is_scheduled:
        publish_at = now_utc

    spot = Spot(
        user_id=current_user.id if current_user else None,
        name=(name or "").strip(),
        memo=memo,
        rating=rating,
        geom=wkb_geom,
        google_map_url=google_url,
        media_url=media_url,
        media_type=media_type,
        visited_at=publish_at,
    )
    db.add(spot)
    db.flush()

    if media_bytes is not None:
        db.add(
            SpotMedia(
                spot_id=spot.id,
                filename=media_filename,
                content_type=media_content_type,
                data=media_bytes,
            )
        )
        spot.media_url = f"/media/{spot.id}"

    if current_user and not is_scheduled:
        followers = db.query(Follow).filter(
            Follow.following_id == current_user.id,
            Follow.status == "accepted",
        ).all()
        for relation in followers:
            add_notification(
                db,
                relation.follower_id,
                current_user.id,
                "new_post",
                (f"@{current_user.username} さんが今日のWITHを投稿しました！"
                 if _daily_with_day_from_memo(spot.memo)
                 else f"@{current_user.username} さんが新しい思い出「{spot.name}」を投稿しました！"),
            )

    db.commit()
    db.refresh(spot)

    pt = to_shape(spot.geom)
    return SpotResponse(
        id=spot.id,
        user_id=spot.user_id,
        username=current_user.username if current_user else "guest",
        display_name=current_user.display_name if current_user else "Guest",
        author_avatar_url=current_user.avatar_url if current_user else None,
        name=spot.name,
        memo=spot.memo,
        media_url=protected_media_url(spot),
        media_type=spot.media_type,
        google_map_url=spot.google_map_url or "",
        latitude=pt.y,
        longitude=pt.x,
        rating=spot.rating,
        visited_at=spot.visited_at,
        likes_count=0,
        is_liked=False,
    )


@app.get("/spots")
def get_spots(
    target_date: Optional[date] = None,
    feed_type: str = "all",
    target_username: Optional[str] = None,
    current_user: Optional[User] = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    query = visible_spots_query(db, current_user)

    if feed_type == "following" and not current_user:
        raise HTTPException(status_code=401, detail="ログインが必要です")
    if feed_type == "following" and current_user:
        following_ids = db.query(Follow.following_id).filter(
            Follow.follower_id == current_user.id,
            Follow.status == "accepted",
        ).subquery()
        query = query.filter(Spot.user_id.in_(following_ids))
    elif feed_type == "user" and target_username:
        clean = target_username.strip()
        author = find_user_by_username_exact_ci(db, clean)
        if author:
            query = query.filter(Spot.user_id == author.id)
        else:
            return []

    if target_date:
        query = query.filter(func.date(Spot.visited_at) == target_date)

    records = query.order_by(Spot.visited_at.desc()).all()
    results = []

    for spot in records:
        daily_day = _daily_with_day_from_memo(spot.memo)
        if daily_day and _daily_with_locked_for_viewer(spot, current_user, db):
            # Return only enough metadata to render a blurred/locked placeholder.
            # Never send the photo, caption, song, title, map coordinates or counts.
            # Do not construct SpotResponse here. The normal post schema can be
            # stricter than this privacy placeholder (for example, map/media fields
            # may be required). Returning a small plain dict prevents one locked
            # TODAY'S WITH from making the entire /spots request fail validation.
            results.append({
                "id": str(spot.id),
                "user_id": str(spot.user_id) if spot.user_id else None,
                "username": spot.author.username if spot.author else "guest",
                "display_name": (spot.author.display_name or spot.author.username) if spot.author else "Guest",
                "author_avatar_url": spot.author.avatar_url if spot.author else None,
                "name": "今日のWITH",
                "memo": f"[[WITH_DAILY_LOCKED:{daily_day}]]",
                "visited_at": spot.visited_at.isoformat() if spot.visited_at else None,
                "likes_count": 0,
                "is_liked": False,
                "daily_with_locked": True,
                "daily_with_day": daily_day,
            })
            continue

        pt = to_shape(spot.geom)
        likes_count = db.query(SpotLike).filter(SpotLike.spot_id == spot.id).count()
        is_liked = False
        if current_user:
            is_liked = db.query(SpotLike).filter(
                SpotLike.spot_id == spot.id,
                SpotLike.user_id == current_user.id,
            ).first() is not None

        results.append(
            SpotResponse(
                id=spot.id,
                user_id=spot.user_id,
                username=spot.author.username if spot.author else "guest",
                display_name=spot.author.display_name or spot.author.username if spot.author else "Guest",
                author_avatar_url=spot.author.avatar_url if spot.author else None,
                name=spot.name,
                memo=spot.memo,
                media_url=protected_media_url(spot),
                media_type=spot.media_type,
                google_map_url=spot.google_map_url or "",
                latitude=pt.y,
                longitude=pt.x,
                rating=spot.rating,
                visited_at=spot.visited_at,
                likes_count=likes_count,
                is_liked=is_liked,
            )
        )
    return results


@app.get("/users/me/liked-spots", response_model=List[SpotResponse])
def get_my_liked_spots(
    current_user: User = Depends(require_current_user),
    db: Session = Depends(get_db),
):
    """Return posts liked by the signed-in user, newest like first."""
    liked_rows = (
        visible_spots_query(db, current_user)
        .join(SpotLike, SpotLike.spot_id == Spot.id)
        .filter(SpotLike.user_id == current_user.id)
        .order_by(SpotLike.created_at.desc())
        .all()
    )

    results = []
    for spot in liked_rows:
        # A previously-liked TODAY'S WITH must not become a back door around the
        # reveal-after-post rule. Hide it until this viewer posts that day's WITH.
        if _daily_with_locked_for_viewer(spot, current_user, db):
            continue

        # Do not expose a private account's post after access has been lost.
        if spot.author and spot.author.id != current_user.id and getattr(spot.author, "is_private", False):
            can_view = db.query(Follow).filter(
                Follow.follower_id == current_user.id,
                Follow.following_id == spot.author.id,
                Follow.status == "accepted",
            ).first() is not None
            if not can_view:
                continue

        pt = to_shape(spot.geom)
        likes_count = db.query(SpotLike).filter(SpotLike.spot_id == spot.id).count()
        results.append(
            SpotResponse(
                id=spot.id,
                user_id=spot.user_id,
                username=spot.author.username if spot.author else "guest",
                display_name=spot.author.display_name or spot.author.username if spot.author else "Guest",
                author_avatar_url=spot.author.avatar_url if spot.author else None,
                name=spot.name,
                memo=spot.memo,
                media_url=protected_media_url(spot),
                media_type=spot.media_type,
                google_map_url=spot.google_map_url or "",
                latitude=pt.y,
                longitude=pt.x,
                rating=spot.rating,
                visited_at=spot.visited_at,
                likes_count=likes_count,
                is_liked=True,
            )
        )

    return results


@app.post("/spots/{spot_id}/like")
async def toggle_like(
    spot_id: uuid.UUID,
    current_user: User = Depends(require_current_user),
    db: Session = Depends(get_db),
):
    spot = db.query(Spot).filter(Spot.id == spot_id).first()
    if not can_view_spot(spot, current_user, db):
        raise HTTPException(status_code=404, detail="Spot not found")

    existing = db.query(SpotLike).filter(
        SpotLike.spot_id == spot_id,
        SpotLike.user_id == current_user.id,
    ).first()

    if existing:
        db.delete(existing)
        db.commit()
        is_liked = False
    else:
        db.add(SpotLike(user_id=current_user.id, spot_id=spot_id))
        db.commit()
        is_liked = True

    count = db.query(SpotLike).filter(SpotLike.spot_id == spot_id).count()

    # Reuse the authenticated WebSocket connection used by DM/comments so every
    # connected viewer of this post sees the like counter change immediately.
    await manager.send_spot_event(
        {
            "event": "like_changed",
            "spot_id": str(spot.id),
            "count": int(count),
            "actor_username": current_user.username,
            "liked": bool(is_liked),
        },
        spot,
        db,
    )

    return {"liked": is_liked, "likes_count": count}


@app.post("/comments/counts")
def get_comment_counts(
    payload: CommentCountsRequest,
    current_user: Optional[User] = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    # One request supplies all counters shown in the current feed. Visibility is
    # checked here as well so a private post count is never leaked.
    requested_ids = list(dict.fromkeys(payload.spot_ids))[:200]
    if not requested_ids:
        return {"counts": {}}

    visible_rows = visible_spots_query(db, current_user).filter(
        Spot.id.in_(requested_ids)
    ).with_entities(Spot.id).all()
    visible_ids = [row[0] for row in visible_rows]
    counts = {str(spot_id): 0 for spot_id in visible_ids}
    if not visible_ids:
        return {"counts": counts}

    stmt = text("""
        SELECT spot_id, COUNT(*) AS count
        FROM spot_comments
        WHERE spot_id IN :spot_ids
        GROUP BY spot_id
    """).bindparams(bindparam("spot_ids", expanding=True))
    rows = db.execute(stmt, {"spot_ids": visible_ids}).mappings().all()
    for row in rows:
        counts[str(row["spot_id"])] = int(row["count"] or 0)
    return {"counts": counts}


@app.get("/spots/{spot_id}/comments")
def get_spot_comments(
    spot_id: uuid.UUID,
    current_user: Optional[User] = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    spot = db.query(Spot).filter(Spot.id == spot_id).first()
    if not can_view_spot(spot, current_user, db):
        raise HTTPException(status_code=404, detail="投稿が見つかりません")

    rows = db.execute(text("""
        SELECT
            c.id, c.content, c.created_at, c.user_id, c.reply_to_id,
            u.username, COALESCE(u.display_name, u.username) AS display_name, u.avatar_url,
            parent_user.username AS reply_to_username
        FROM spot_comments c
        JOIN users u ON u.id = c.user_id
        LEFT JOIN spot_comments parent ON parent.id = c.reply_to_id
        LEFT JOIN users parent_user ON parent_user.id = parent.user_id
        WHERE c.spot_id = :spot_id
        ORDER BY c.created_at ASC
        LIMIT 200
    """), {"spot_id": spot_id}).mappings().all()

    count = db.execute(text("""
        SELECT COUNT(*) AS count
        FROM spot_comments
        WHERE spot_id = :spot_id
    """), {"spot_id": spot_id}).scalar() or 0

    viewer_id = current_user.id if current_user else None
    comments = []
    for row in rows:
        comments.append({
            "id": str(row["id"]),
            "user_id": str(row["user_id"]),
            "username": row["username"],
            "display_name": row["display_name"],
            "avatar_url": row["avatar_url"],
            "content": row["content"],
            "created_at": row["created_at"].isoformat() if row["created_at"] else None,
            "can_delete": bool(viewer_id and viewer_id == row["user_id"]),
            "can_reply": bool(viewer_id),
            "reply_to_comment_id": str(row["reply_to_id"]) if row["reply_to_id"] else None,
            "reply_to_username": row["reply_to_username"],
        })

    return {"comments": comments, "count": int(count)}


@app.post("/spots/{spot_id}/comments")
async def create_spot_comment(
    spot_id: uuid.UUID,
    payload: CommentCreate,
    current_user: User = Depends(require_current_user),
    db: Session = Depends(get_db),
):
    spot = db.query(Spot).filter(Spot.id == spot_id).first()
    if not can_view_spot(spot, current_user, db):
        raise HTTPException(status_code=404, detail="投稿が見つかりません")

    content = (payload.content or "").strip()
    if not content:
        raise HTTPException(status_code=400, detail="コメントを入力してください")
    # Resolve a reply by its original comment ID, not by an arbitrary @mention.
    # This makes forged mentions harmless and guarantees the recipient is real.
    reply_to_id = payload.reply_to_comment_id
    reply_target = None
    if reply_to_id:
        reply_target = db.execute(text("""
            SELECT parent.id, parent.user_id, u.username
            FROM spot_comments parent
            JOIN users u ON u.id = parent.user_id
            WHERE parent.id = :parent_id AND parent.spot_id = :spot_id
        """), {"parent_id": reply_to_id, "spot_id": spot.id}).mappings().first()
        if not reply_target:
            raise HTTPException(status_code=404, detail="返信先のコメントが見つかりません")
        mention = f"@{reply_target['username']}"
        # A visible, canonical @username prefix accompanies every reply.
        if not (content.lower().startswith((mention + " ").lower()) or
                content.lower() == mention.lower() or
                content.lower().startswith((mention + "\n").lower())):
            content = f"{mention} {content}"
        if not content[len(mention):].strip():
            raise HTTPException(status_code=400, detail="返信内容を入力してください")
    if len(content) > 500:
        raise HTTPException(status_code=400, detail="コメントは500文字以内で入力してください")

    comment_id = uuid.uuid4()
    created_at = datetime.utcnow()
    db.execute(text("""
        INSERT INTO spot_comments (id, spot_id, user_id, content, created_at, reply_to_id)
        VALUES (:id, :spot_id, :user_id, :content, :created_at, :reply_to_id)
    """), {
        "id": comment_id,
        "spot_id": spot.id,
        "user_id": current_user.id,
        "content": content,
        "created_at": created_at,
        "reply_to_id": reply_to_id,
    })

    preview = content.replace("\n", " ")[:80]
    reply_recipient_id = reply_target["user_id"] if reply_target else None
    if reply_target and reply_recipient_id != current_user.id:
        add_notification(
            db, reply_recipient_id, current_user.id, "comment_reply",
            f"@{current_user.username} さんがあなたのコメントに返信しました: {preview}",
            comment_id=comment_id,
        )
    # The post owner also receives normal comment notifications, unless they
    # are the author or were already notified as this reply's recipient.
    if spot.user_id and spot.user_id not in (current_user.id, reply_recipient_id):
        add_notification(
            db, spot.user_id, current_user.id, "comment",
            f"@{current_user.username} さんが『{spot.name}』にコメントしました: {preview}",
            comment_id=comment_id,
        )

    db.commit()
    count = db.execute(
        text("SELECT COUNT(*) FROM spot_comments WHERE spot_id = :spot_id"),
        {"spot_id": spot.id},
    ).scalar() or 0

    # Push the new count immediately to every currently connected user who is
    # allowed to see this post. The browser uses this for the feed badge even
    # when the comment panel itself is closed.
    await manager.send_spot_event(
        {
            "event": "comment_created",
            "spot_id": str(spot.id),
            "comment_id": str(comment_id),
            "count": int(count),
        },
        spot,
        db,
    )
    # Targeted live event for the person being replied to. Other clients keep
    # the existing 4-second notification polling as a reconnection fallback.
    if reply_target and reply_recipient_id != current_user.id:
        try:
            await manager.send_personal_message({
                "event": "comment_reply_notification",
                "spot_id": str(spot.id),
                "comment_id": str(comment_id),
            }, reply_target["username"])
        except Exception:
            pass  # Notification is already safely committed to the database.

    return {
        "comment": {
            "id": str(comment_id),
            "user_id": str(current_user.id),
            "username": current_user.username,
            "display_name": current_user.display_name or current_user.username,
            "avatar_url": current_user.avatar_url,
            "content": content,
            "created_at": created_at.isoformat(),
            "can_delete": True,
            "can_reply": True,
            "reply_to_comment_id": str(reply_to_id) if reply_to_id else None,
            "reply_to_username": reply_target["username"] if reply_target else None,
        },
        "count": int(count),
    }


@app.delete("/comments/{comment_id}")
async def delete_spot_comment(
    comment_id: uuid.UUID,
    current_user: User = Depends(require_current_user),
    db: Session = Depends(get_db),
):
    row = db.execute(text("""
        SELECT id, spot_id, user_id, content, created_at
        FROM spot_comments
        WHERE id = :comment_id
        FOR UPDATE
    """), {"comment_id": comment_id}).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="コメントが見つかりません")

    spot = db.query(Spot).filter(Spot.id == row["spot_id"]).first()
    if not spot:
        raise HTTPException(status_code=404, detail="投稿が見つかりません")

    if current_user.id != row["user_id"]:
        raise HTTPException(status_code=403, detail="コメントした本人だけが削除できます")

    # Delete the associated notification in the *same transaction*, including
    # notifications the recipient has already read. The FK also ensures cleanup
    # if a comment disappears because its parent post is deleted.
    removed_linked = db.execute(text("""
        DELETE FROM notifications
        WHERE type IN ('comment', 'comment_reply') AND comment_id = :comment_id
    """), {"comment_id": comment_id}).rowcount

    # Notifications created before comment_id tracking have a NULL comment_id.
    # Match the original text and nearest creation time, removing at most one
    # matching legacy notification (never a different comment's notification).
    if not removed_linked and spot.user_id and spot.user_id != current_user.id:
        legacy_preview = (row["content"] or "").replace("\n", " ")[:80]
        legacy_message = (
            f"@{current_user.username} さんが『{spot.name}』にコメントしました: {legacy_preview}"
        )[:255]
        db.execute(text("""
            DELETE FROM notifications
            WHERE id = (
                SELECT id FROM notifications
                WHERE type = 'comment'
                  AND comment_id IS NULL
                  AND recipient_id = :recipient_id
                  AND sender_id = :sender_id
                  AND message = :message
                  AND ABS(EXTRACT(EPOCH FROM (created_at - :created_at))) <= 180
                ORDER BY ABS(EXTRACT(EPOCH FROM (created_at - :created_at))), created_at
                LIMIT 1
            )
        """), {
            "recipient_id": spot.user_id,
            "sender_id": current_user.id,
            "message": legacy_message,
            "created_at": row["created_at"],
        })

    db.execute(text("DELETE FROM spot_comments WHERE id = :comment_id"), {"comment_id": comment_id})
    db.commit()
    count = db.execute(
        text("SELECT COUNT(*) FROM spot_comments WHERE spot_id = :spot_id"),
        {"spot_id": spot.id},
    ).scalar() or 0

    await manager.send_spot_event(
        {
            "event": "comment_deleted",
            "spot_id": str(spot.id),
            "comment_id": str(comment_id),
            "count": int(count),
        },
        spot,
        db,
    )

    return {"status": "deleted", "count": int(count)}


@app.delete("/spots/{spot_id}")
def delete_spot(
    spot_id: uuid.UUID,
    current_user: User = Depends(require_current_user),
    db: Session = Depends(get_db),
):
    spot = db.query(Spot).filter(Spot.id == spot_id).first()
    if not spot:
        raise HTTPException(status_code=404, detail="Spot not found")
    if spot.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="他人の投稿は削除できません")

    # Legacy compatibility: remove an old local upload if it still exists.
    # New uploads live in spot_media and are deleted automatically by ON DELETE CASCADE.
    if spot.media_url and spot.media_url.startswith("/static/uploads/"):
        local_path = local_upload_path(spot.media_url)
        if local_path is not None:
            try:
                os.remove(local_path)
            except Exception:
                pass

    db.delete(spot)
    db.commit()
    return {"message": "deleted successfully"}


# --- SHARED WITH: one shared memory, two people ---

def _shared_with_row_dict(row):
    if not row:
        return None
    mapping = row._mapping if hasattr(row, "_mapping") else row
    return {key: mapping[key] for key in mapping.keys()}


def _shared_with_status_for_spot(db: Session, spot: Spot, current_user: Optional[User]):
    if not current_user:
        return {"spot_id": str(spot.id), "state": "none"}
    invite_row = db.execute(text("""
        SELECT i.id, i.status, i.owner_id, i.invitee_id,
               owner.username AS owner_username, COALESCE(owner.display_name, owner.username) AS owner_display_name, owner.avatar_url AS owner_avatar_url,
               invitee.username AS invitee_username, COALESCE(invitee.display_name, invitee.username) AS invitee_display_name, invitee.avatar_url AS invitee_avatar_url
        FROM shared_with_invites i
        JOIN users owner ON owner.id = i.owner_id
        JOIN users invitee ON invitee.id = i.invitee_id
        WHERE i.spot_id = :spot_id LIMIT 1
    """), {"spot_id": spot.id}).first()
    if not invite_row:
        return {"spot_id": str(spot.id), "state": "available" if spot.user_id == current_user.id else "none", "is_owner": spot.user_id == current_user.id}
    invite = _shared_with_row_dict(invite_row)
    contribution_row = db.execute(text("""
        SELECT c.id, c.caption, c.song_title, c.song_url, c.created_at, u.username, COALESCE(u.display_name, u.username) AS display_name, u.avatar_url
        FROM shared_with_contributions c JOIN users u ON u.id = c.user_id
        WHERE c.spot_id = :spot_id LIMIT 1
    """), {"spot_id": spot.id}).first()
    contribution = None
    if contribution_row:
        c = _shared_with_row_dict(contribution_row)
        contribution = {"id": str(c["id"]), "username": c["username"], "display_name": c["display_name"], "avatar_url": c["avatar_url"],
                        "caption": c["caption"] or "", "song_title": c["song_title"] or "", "song_url": c["song_url"] or "",
                        "created_at": c["created_at"].isoformat() if c["created_at"] else None,
                        "media_url": f"/shared-with/contributions/{c['id']}/media"}
    is_owner = str(invite["owner_id"]) == str(current_user.id)
    is_invitee = str(invite["invitee_id"]) == str(current_user.id)
    return {
        "spot_id": str(spot.id), "state": invite["status"], "invite_id": str(invite["id"]), "is_owner": is_owner, "is_invitee": is_invitee,
        "owner": {"username": invite["owner_username"], "display_name": invite["owner_display_name"], "avatar_url": invite["owner_avatar_url"]},
        "invitee": {"username": invite["invitee_username"], "display_name": invite["invitee_display_name"], "avatar_url": invite["invitee_avatar_url"]},
        "contribution": contribution,
        "can_contribute": bool(is_invitee and invite["status"] == "accepted" and not contribution),
    }


@app.post("/shared-with/{spot_id}/invite")
async def create_shared_with_invite(spot_id: uuid.UUID, payload: SharedWithInviteCreate, current_user: User = Depends(require_current_user), db: Session = Depends(get_db)):
    spot = db.query(Spot).filter(Spot.id == spot_id).first()
    if not spot or spot.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="投稿が見つかりません")

    username = (payload.username or "").strip().lstrip("@")
    invitee = find_user_by_username_exact_ci(db, username)
    if not invitee:
        raise HTTPException(status_code=404, detail="招待するユーザーが見つかりません")
    if invitee.id == current_user.id:
        raise HTTPException(status_code=400, detail="自分自身は招待できません")
    if not can_view_spot(spot, invitee, db):
        raise HTTPException(status_code=403, detail="このユーザーは現在この投稿を閲覧できません。非公開アカウントの場合は先にフォローを承認してください。")

    existing = db.execute(
        text("SELECT id, invitee_id, status FROM shared_with_invites WHERE spot_id = :spot_id LIMIT 1"),
        {"spot_id": spot.id},
    ).first()
    if existing:
        item = _shared_with_row_dict(existing)
        if str(item["invitee_id"]) == str(invitee.id) and item["status"] in {"pending", "accepted"}:
            return {
                "status": item["status"],
                "invite_id": str(item["id"]),
                "already_exists": True,
            }
        raise HTTPException(status_code=409, detail="この投稿にはすでに別のSHARED WITH招待があります")

    invite_id = uuid.uuid4()
    invitee_username = invitee.username
    sender_username = current_user.username

    db.execute(
        text("""INSERT INTO shared_with_invites (id, spot_id, owner_id, invitee_id, status)
                VALUES (:id,:spot_id,:owner_id,:invitee_id,'pending')"""),
        {
            "id": invite_id,
            "spot_id": spot.id,
            "owner_id": current_user.id,
            "invitee_id": invitee.id,
        },
    )
    add_notification(
        db,
        invitee.id,
        current_user.id,
        "shared_with_invite",
        f"@{sender_username} さんからSHARED WITHに招待されました！",
    )
    db.commit()

    # Realtime delivery is best-effort only. A WebSocket problem must never turn
    # a successfully committed invite into an HTTP error.
    try:
        await manager.send_personal_message(
            {
                "event": "shared_with_invite",
                "spot_id": str(spot.id),
                "invite_id": str(invite_id),
                "sender_username": sender_username,
            },
            invitee_username,
        )
    except Exception as exc:
        print(f"[SHARED WITH realtime invite note] {exc}", flush=True)

    return {"status": "pending", "invite_id": str(invite_id)}


@app.get("/shared-with/incoming")
def get_shared_with_incoming(current_user: User = Depends(require_current_user), db: Session = Depends(get_db)):
    rows = db.execute(text("""
        SELECT i.id, i.spot_id, i.status, i.created_at,
               u.username AS owner_username,
               COALESCE(u.display_name,u.username) AS owner_display_name,
               u.avatar_url AS owner_avatar_url,
               s.name AS spot_name,
               EXISTS(
                   SELECT 1 FROM shared_with_contributions c
                   WHERE c.spot_id = i.spot_id
               ) AS has_contribution
        FROM shared_with_invites i
        JOIN users u ON u.id=i.owner_id
        JOIN spots s ON s.id=i.spot_id
        WHERE i.invitee_id=:user_id
          AND i.status IN ('pending','accepted')
        ORDER BY i.created_at DESC
    """), {"user_id":current_user.id}).all()
    result=[]
    for row in rows:
        item=_shared_with_row_dict(row)
        result.append({"id":str(item["id"]),"spot_id":str(item["spot_id"]),"status":item["status"],
                       "created_at":item["created_at"].isoformat() if item["created_at"] else None,
                       "owner_username":item["owner_username"],"owner_display_name":item["owner_display_name"],"owner_avatar_url":item["owner_avatar_url"],
                       "spot_name":item["spot_name"] or "思い出",
                       "has_contribution":bool(item["has_contribution"])})
    return result


@app.post("/shared-with/invites/{invite_id}/decision")
async def decide_shared_with_invite(invite_id: uuid.UUID, payload: SharedWithDecision, current_user: User = Depends(require_current_user), db: Session = Depends(get_db)):
    action = (payload.action or "").strip().lower()
    if action not in {"accept", "decline"}:
        raise HTTPException(status_code=400, detail="操作が正しくありません")

    row = db.execute(
        text("""SELECT i.id,i.spot_id,i.owner_id,i.invitee_id,i.status,u.username AS owner_username
                FROM shared_with_invites i
                JOIN users u ON u.id=i.owner_id
                WHERE i.id=:id LIMIT 1"""),
        {"id": invite_id},
    ).first()
    if not row:
        raise HTTPException(status_code=404, detail="招待が見つかりません")

    item = _shared_with_row_dict(row)
    if str(item["invitee_id"]) != str(current_user.id):
        raise HTTPException(status_code=403, detail="この招待は操作できません")

    # Idempotent retries: if the first request committed but the browser did not
    # receive the response, repeat the same action as success.
    if item["status"] != "pending":
        expected = "accepted" if action == "accept" else "declined"
        if item["status"] == expected:
            return {
                "status": item["status"],
                "spot_id": str(item["spot_id"]),
                "already_done": True,
            }
        return {"status": item["status"], "spot_id": str(item["spot_id"])}

    new_status = "accepted" if action == "accept" else "declined"
    db.execute(
        text("UPDATE shared_with_invites SET status=:status, responded_at=CURRENT_TIMESTAMP WHERE id=:id"),
        {"status": new_status, "id": invite_id},
    )

    owner = db.query(User).filter(User.id == item["owner_id"]).first()
    owner_username = owner.username if owner else None
    if owner:
        add_notification(
            db,
            owner.id,
            current_user.id,
            "shared_with_accepted" if new_status == "accepted" else "shared_with_declined",
            f"@{current_user.username} さんがSHARED WITHに参加しました！"
            if new_status == "accepted"
            else f"@{current_user.username} さんがSHARED WITHの招待を辞退しました。",
        )
    db.commit()

    if owner_username:
        try:
            await manager.send_personal_message(
                {
                    "event": "shared_with_changed",
                    "spot_id": str(item["spot_id"]),
                    "status": new_status,
                },
                owner_username,
            )
        except Exception as exc:
            print(f"[SHARED WITH realtime decision note] {exc}", flush=True)

    return {"status": new_status, "spot_id": str(item["spot_id"])}



@app.delete("/shared-with/{spot_id}")
async def cancel_shared_with(
    spot_id: uuid.UUID,
    current_user: User = Depends(require_current_user),
    db: Session = Depends(get_db),
):
    spot = db.query(Spot).filter(Spot.id == spot_id).first()
    if not spot:
        raise HTTPException(status_code=404, detail="投稿が見つかりません")

    row = db.execute(
        text("""
            SELECT i.id, i.owner_id, i.invitee_id, i.status,
                   owner.username AS owner_username,
                   invitee.username AS invitee_username
            FROM shared_with_invites i
            JOIN users owner ON owner.id = i.owner_id
            JOIN users invitee ON invitee.id = i.invitee_id
            WHERE i.spot_id = :spot_id
            LIMIT 1
        """),
        {"spot_id": spot.id},
    ).first()
    if not row:
        # If the owner retries after a successful cancel whose response was lost,
        # treat it as already cancelled instead of showing a false failure.
        if spot.user_id == current_user.id:
            return {"status": "cancelled", "spot_id": str(spot.id), "already_done": True}
        raise HTTPException(status_code=404, detail="SHARED WITHが見つかりません")

    item = _shared_with_row_dict(row)
    is_owner = str(item["owner_id"]) == str(current_user.id)
    is_invitee = str(item["invitee_id"]) == str(current_user.id)
    if not (is_owner or is_invitee):
        raise HTTPException(status_code=403, detail="このSHARED WITHはキャンセルできません")

    other_user_id = item["invitee_id"] if is_owner else item["owner_id"]
    other_username = item["invitee_username"] if is_owner else item["owner_username"]

    # Cancel the collaboration and remove the invitee's contribution with it.
    db.execute(
        text("DELETE FROM shared_with_contributions WHERE spot_id = :spot_id"),
        {"spot_id": spot.id},
    )
    db.execute(
        text("DELETE FROM shared_with_invites WHERE spot_id = :spot_id"),
        {"spot_id": spot.id},
    )

    add_notification(
        db,
        other_user_id,
        current_user.id,
        "shared_with_cancelled",
        f"@{current_user.username} さんがSHARED WITHをキャンセルしました。",
    )
    db.commit()

    try:
        await manager.send_spot_event(
            {
                "event": "shared_with_changed",
                "spot_id": str(spot.id),
                "status": "cancelled",
            },
            spot,
            db,
        )
        await manager.send_personal_message(
            {
                "event": "shared_with_changed",
                "spot_id": str(spot.id),
                "status": "cancelled",
            },
            other_username,
        )
    except Exception:
        pass

    return {"status": "cancelled", "spot_id": str(spot.id)}


@app.post("/shared-with/statuses")
def get_shared_with_statuses(payload: SharedWithStatusRequest, current_user: User = Depends(require_current_user), db: Session = Depends(get_db)):
    results={}
    for spot_id in payload.spot_ids[:100]:
        spot=db.query(Spot).filter(Spot.id==spot_id).first()
        if not spot or not can_view_spot(spot,current_user,db): continue
        results[str(spot.id)] = _shared_with_status_for_spot(db,spot,current_user)
    return results


@app.post("/shared-with/{spot_id}/contribute")
async def contribute_shared_with(spot_id: uuid.UUID, caption: str = Form(""), song_title: str = Form(""), song_url: str = Form(""), file: UploadFile = File(...), current_user: User = Depends(require_current_user), db: Session = Depends(get_db)):
    spot=db.query(Spot).filter(Spot.id==spot_id).first()
    if not spot or not can_view_spot(spot,current_user,db): raise HTTPException(status_code=404,detail="投稿が見つかりません")
    row=db.execute(text("SELECT id,invitee_id,owner_id,status FROM shared_with_invites WHERE spot_id=:spot_id LIMIT 1"),{"spot_id":spot.id}).first()
    if not row: raise HTTPException(status_code=404,detail="SHARED WITHの招待が見つかりません")
    invite=_shared_with_row_dict(row)
    if str(invite["invitee_id"])!=str(current_user.id) or invite["status"]!="accepted": raise HTTPException(status_code=403,detail="この投稿には追加できません")
    if db.execute(text("SELECT id FROM shared_with_contributions WHERE spot_id=:spot_id LIMIT 1"),{"spot_id":spot.id}).first(): raise HTTPException(status_code=409,detail="すでに思い出が追加されています")
    media_bytes=await file.read()
    if not media_bytes: raise HTTPException(status_code=400,detail="写真を選択してください")
    content_type=(file.content_type or "application/octet-stream").split(";",1)[0].lower()
    if not content_type.startswith("image/"): raise HTTPException(status_code=400,detail="SHARED WITHには画像を選択してください")
    cid=uuid.uuid4()
    db.execute(text("""INSERT INTO shared_with_contributions (id,spot_id,user_id,caption,song_title,song_url,filename,content_type,data) VALUES (:id,:spot_id,:user_id,:caption,:song_title,:song_url,:filename,:content_type,:data)"""),
               {"id":cid,"spot_id":spot.id,"user_id":current_user.id,"caption":(caption or "").strip()[:500],"song_title":(song_title or "").strip()[:255],"song_url":(song_url or "").strip()[:1000],"filename":os.path.basename(file.filename or "shared-with.jpg"),"content_type":content_type,"data":media_bytes})
    owner=db.query(User).filter(User.id==invite["owner_id"]).first()
    if owner: add_notification(db,owner.id,current_user.id,"shared_with_contribution",f"@{current_user.username} さんがSHARED WITHに思い出を追加しました！")
    db.commit()
    try: await manager.send_spot_event({"event":"shared_with_changed","spot_id":str(spot.id),"status":"accepted"},spot,db)
    except Exception: pass
    return {"status":"created","id":str(cid)}


@app.api_route("/shared-with/contributions/{contribution_id}/media", methods=["GET","HEAD"])
def serve_shared_with_media(contribution_id: uuid.UUID, request: Request, db: Session = Depends(get_db)):
    current_user = media_current_user(request, db)
    row=db.execute(text("SELECT c.spot_id,c.content_type,c.data FROM shared_with_contributions c WHERE c.id=:id LIMIT 1"),{"id":contribution_id}).first()
    if not row: raise HTTPException(status_code=404,detail="Media not found")
    item=_shared_with_row_dict(row)
    spot=db.query(Spot).filter(Spot.id==item["spot_id"]).first()
    if not can_view_spot(spot,current_user,db): raise HTTPException(status_code=404,detail="Media not found")
    data=bytes(item["data"]); ctype=(item["content_type"] or "image/jpeg").split(";",1)[0].lower()
    return Response(content=b"" if request.method=="HEAD" else data, media_type=ctype, headers={"Cache-Control":NO_STORE,"Content-Disposition":"inline","X-Content-Type-Options":"nosniff"})


# --- Notifications ---

@app.get("/notifications")
def get_notifications(
    current_user: User = Depends(require_current_user),
    db: Session = Depends(get_db),
):
    notifications = db.query(Notification).filter(
        Notification.recipient_id == current_user.id
    ).order_by(desc(Notification.created_at)).limit(30).all()

    return [
        {
            "id": str(item.id),
            "type": item.type,
            "message": item.message,
            "is_read": item.is_read,
            "created_at": item.created_at.isoformat() if item.created_at else None,
            "sender_username": item.sender.username if item.sender else "someone",
            "sender_avatar_url": item.sender.avatar_url if item.sender else None,
        }
        for item in notifications
        if item.type != "dm"
        and (item.type != "new_post" or can_view_user_posts(item.sender, current_user, db))
    ]


@app.get("/notifications/counts")
def get_notification_counts(
    current_user: User = Depends(require_current_user),
    db: Session = Depends(get_db),
):
    unread_rows = db.query(Notification).filter(
        Notification.recipient_id == current_user.id,
        Notification.is_read.is_(False),
    ).all()

    # Follow requests and SHARED WITH invites are counted from their live
    # pending state below, so exclude their notification rows to avoid
    # double-counting. DM also has its own badge.
    general_unread = 0
    dm_unread = 0
    dm_by_sender = {}

    for item in unread_rows:
        if item.type == "dm":
            dm_unread += 1
            sender_username = item.sender.username if item.sender else "unknown"
            key = sender_username.lower()
            dm_by_sender[key] = dm_by_sender.get(key, 0) + 1
            continue

        if item.type in {"follow_request", "shared_with_invite"}:
            continue

        if item.type == "new_post" and not can_view_user_posts(item.sender, current_user, db):
            continue

        general_unread += 1

    pending_follow_requests = db.query(Follow).filter(
        Follow.following_id == current_user.id,
        Follow.status == "pending",
    ).count()

    pending_shared_with = db.execute(
        text("""
            SELECT COUNT(*)
            FROM shared_with_invites
            WHERE invitee_id = :user_id
              AND status = 'pending'
        """),
        {"user_id": current_user.id},
    ).scalar() or 0

    return {
        "notification_count": int(general_unread + pending_follow_requests + pending_shared_with),
        "general_unread": int(general_unread),
        "pending_follow_requests": int(pending_follow_requests),
        "pending_shared_with": int(pending_shared_with),
        "dm_count": int(dm_unread),
        "dm_by_sender": dm_by_sender,
    }


@app.post("/notifications/read")
def mark_notifications_read(
    current_user: User = Depends(require_current_user),
    db: Session = Depends(get_db),
):
    # Opening the bell must not clear unread DMs.
    db.query(Notification).filter(
        Notification.recipient_id == current_user.id,
        Notification.is_read.is_(False),
        Notification.type != "dm",
    ).update({"is_read": True}, synchronize_session=False)
    db.commit()
    return {"status": "ok"}


# --- Direct messages + WebSocket ---

class ConnectionManager:
    def __init__(self):
        # Keep every tab/device connected for the same account.
        self.active_connections: Dict[str, List[WebSocket]] = {}

    async def connect(self, username: str, websocket: WebSocket):
        await websocket.accept()
        key = username.lower()
        bucket = self.active_connections.setdefault(key, [])
        if websocket not in bucket:
            bucket.append(websocket)

    def disconnect(self, username: str, websocket: Optional[WebSocket] = None):
        key = username.lower()
        if websocket is None:
            self.active_connections.pop(key, None)
            return
        bucket = self.active_connections.get(key, [])
        bucket = [item for item in bucket if item is not websocket]
        if bucket:
            self.active_connections[key] = bucket
        else:
            self.active_connections.pop(key, None)

    async def send_personal_message(self, message: dict, recipient_username: str):
        sockets = list(self.active_connections.get(recipient_username.lower(), []))
        if not sockets:
            return
        payload = json.dumps(message, ensure_ascii=False)
        stale = []
        for websocket in sockets:
            try:
                await websocket.send_text(payload)
            except Exception:
                stale.append(websocket)
        for websocket in stale:
            self.disconnect(recipient_username, websocket)

    async def send_spot_event(self, message: dict, spot: Spot, db: Session):
        """Send a realtime post event only to connected users who may view it."""
        connected_usernames = list(self.active_connections.keys())
        for username in connected_usernames:
            try:
                viewer = find_user_by_username_exact_ci(db, username)
                if viewer and can_view_spot(spot, viewer, db):
                    await self.send_personal_message(message, viewer.username)
            except Exception:
                # A stale websocket/user must never make comment creation fail.
                continue


manager = ConnectionManager()


@app.get("/messages/conversations", response_model=List[UserProfile])
def get_conversations(
    current_user: User = Depends(require_current_user),
    db: Session = Depends(get_db),
):
    user_ids = db.query(DirectMessage.recipient_id).filter(
        DirectMessage.sender_id == current_user.id
    ).union(
        db.query(DirectMessage.sender_id).filter(
            DirectMessage.recipient_id == current_user.id
        )
    ).all()
    unique_ids = [uid[0] for uid in user_ids]
    users = db.query(User).filter(User.id.in_(unique_ids)).all() if unique_ids else []
    return [build_user_profile(user, current_user, db) for user in users]


@app.post("/messages/read/{partner_username}")
async def mark_messages_read(
    partner_username: str,
    current_user: User = Depends(require_current_user),
    db: Session = Depends(get_db),
):
    clean = partner_username.strip()
    partner = find_user_by_username_exact_ci(db, clean)
    if not partner:
        raise HTTPException(status_code=404, detail="ユーザーが見つかりません")

    updated = db.query(Notification).filter(
        Notification.recipient_id == current_user.id,
        Notification.sender_id == partner.id,
        Notification.type == "dm",
        Notification.is_read.is_(False),
    ).update({"is_read": True}, synchronize_session=False)
    db.commit()

    # Sync every open tab/device for this account immediately.
    await manager.send_personal_message(
        {
            "event": "dm_read",
            "partner_username": partner.username,
            "count": int(updated or 0),
        },
        current_user.username,
    )

    return {"status": "ok", "read_count": int(updated or 0)}


@app.get("/messages/{partner_username}", response_model=List[DMResponse])
def get_messages(
    partner_username: str,
    current_user: User = Depends(require_current_user),
    db: Session = Depends(get_db),
):
    clean = partner_username.strip()
    partner = find_user_by_username_exact_ci(db, clean)
    if not partner:
        raise HTTPException(status_code=404, detail="ユーザーが見つかりません")

    messages = db.query(DirectMessage).filter(
        or_(
            and_(DirectMessage.sender_id == current_user.id, DirectMessage.recipient_id == partner.id),
            and_(DirectMessage.sender_id == partner.id, DirectMessage.recipient_id == current_user.id),
        )
    ).order_by(DirectMessage.created_at.asc()).all()

    sender_cache = {current_user.id: current_user.username, partner.id: partner.username}
    return [
        DMResponse(
            id=message.id,
            sender_id=message.sender_id,
            sender_username=sender_cache.get(message.sender_id, "unknown"),
            recipient_id=message.recipient_id,
            content=message.content,
            created_at=message.created_at,
        )
        for message in messages
    ]


@app.post("/messages", response_model=DMResponse)
async def send_message(
    msg_in: DMCreate,
    current_user: User = Depends(require_current_user),
    db: Session = Depends(get_db),
):
    clean = msg_in.recipient_username.strip()
    recipient = find_user_by_username_exact_ci(db, clean)
    if not recipient:
        raise HTTPException(status_code=404, detail="送信先のユーザーが見つかりません")

    msg = DirectMessage(
        sender_id=current_user.id,
        recipient_id=recipient.id,
        content=msg_in.content.strip(),
    )
    db.add(msg)
    db.flush()

    # Keep unread DM state in PostgreSQL so the count is exact across
    # refreshes, devices, deploys, and reconnects. Store the message id in the
    # hidden notification payload so deletion can remove the matching unread row.
    add_notification(
        db,
        recipient.id,
        current_user.id,
        "dm",
        f"dm:{msg.id}",
    )

    db.commit()
    db.refresh(msg)

    msg_data = {
        "event": "dm_created",
        "id": str(msg.id),
        "sender_username": current_user.username,
        "recipient_username": recipient.username,
        "content": msg.content,
        "created_at": msg.created_at.isoformat() if msg.created_at else None,
    }
    await manager.send_personal_message(msg_data, recipient.username)
    await manager.send_personal_message(msg_data, current_user.username)

    return DMResponse(
        id=msg.id,
        sender_id=msg.sender_id,
        sender_username=current_user.username,
        recipient_id=msg.recipient_id,
        content=msg.content,
        created_at=msg.created_at,
    )


@app.delete("/messages/{message_id}")
async def delete_message(
    message_id: uuid.UUID,
    current_user: User = Depends(require_current_user),
    db: Session = Depends(get_db),
):
    msg = db.query(DirectMessage).filter(DirectMessage.id == message_id).first()
    if not msg:
        raise HTTPException(status_code=404, detail="メッセージが見つかりません")
    if msg.sender_id != current_user.id:
        raise HTTPException(status_code=403, detail="自分の送信メッセージのみ削除できます")

    recipient = db.query(User).filter(User.id == msg.recipient_id).first()
    recipient_username = recipient.username if recipient else None

    db.query(Notification).filter(
        Notification.recipient_id == msg.recipient_id,
        Notification.sender_id == msg.sender_id,
        Notification.type == "dm",
        Notification.message == f"dm:{msg.id}",
    ).delete(synchronize_session=False)

    db.delete(msg)
    db.commit()

    event = {
        "event": "dm_deleted",
        "id": str(message_id),
        "sender_username": current_user.username,
        "recipient_username": recipient_username,
    }
    await manager.send_personal_message(event, current_user.username)
    if recipient_username:
        await manager.send_personal_message(event, recipient_username)
    return {"status": "deleted", "id": str(message_id)}


@app.websocket("/ws/dm")
async def websocket_dm_endpoint(
    websocket: WebSocket,
    token: str = Query(...),
    db: Session = Depends(get_db),
):
    try:
        secret_key, algorithm = authentication_key()
        if not secret_key:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

        payload = jwt.decode(token, secret_key, algorithms=[algorithm], options={"require_exp": True, "require_sub": True})
        username = payload.get("sub")
        if not username or payload.get("purpose") or payload.get("aud"):
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

        user = find_user_by_username_exact_ci(db, username)
        if not user:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
    except Exception:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await manager.connect(user.username, websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(user.username, websocket)
    except Exception:
        manager.disconnect(user.username, websocket)


# --- YouTube music search ---

@app.get("/api/music/search")
async def youtube_music_search(q: str, limit: int = 10):
    import httpx

    query = (q or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="Enter a song or artist name.")

    api_key = os.getenv("YOUTUBE_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(status_code=500, detail="YOUTUBE_API_KEY is not configured on the server.")

    safe_limit = max(1, min(int(limit or 10), 10))
    params = {
        "part": "snippet",
        "q": query,
        "type": "video",
        "maxResults": safe_limit,
        "key": api_key,
        "regionCode": "JP",
        "relevanceLanguage": "ja",
        "safeSearch": "moderate",
    }

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.get(
                "https://www.googleapis.com/youtube/v3/search",
                params=params,
            )
    except httpx.HTTPError:
        raise HTTPException(status_code=502, detail="Could not connect to YouTube API.")

    if response.status_code != 200:
        try:
            payload = response.json()
            message = payload.get("error", {}).get("message") or "YouTube search failed."
        except Exception:
            message = "YouTube search failed."
        raise HTTPException(status_code=response.status_code, detail=message)

    payload = response.json()
    items = []

    for item in payload.get("items", []):
        video_id = (item.get("id") or {}).get("videoId")
        snippet = item.get("snippet") or {}
        if not video_id:
            continue

        thumbnails = snippet.get("thumbnails") or {}
        cover_url = (
            (thumbnails.get("high") or {}).get("url")
            or (thumbnails.get("medium") or {}).get("url")
            or (thumbnails.get("default") or {}).get("url")
            or ""
        )

        items.append(
            {
                "youtube_video_id": video_id,
                "title": snippet.get("title") or "",
                "artist": snippet.get("channelTitle") or "",
                "cover_url": cover_url,
                "external_url": f"https://www.youtube.com/watch?v={video_id}",
                "embed_url": f"https://www.youtube.com/embed/{video_id}",
            }
        )

    return {"items": items}


# --- WITHLOG NEWS: read-only RSS headline aggregator (no API key required). ---
# Always fetch fixed provider endpoints on the server: browsers cannot fetch RSS
# directly across origins. No arbitrary URL or personal information is sent.
import hashlib as _news_hashlib
import urllib.request as _news_urlrequest
import xml.etree.ElementTree as _news_etree
from concurrent.futures import ThreadPoolExecutor as _NewsExecutor, as_completed as _news_completed
from email.utils import parsedate_to_datetime as _news_parse_date
from urllib.parse import urlsplit as _news_urlsplit

_NEWS_FEEDS = {
    "japan": ("https://news.web.nhk/n-data/conf/na/rss/cat0.xml", "NHK NEWS", "jp"),
    "world_ja": ("https://news.web.nhk/n-data/conf/na/rss/cat6.xml", "NHK 国際", "world"),
    "world_en": ("https://feeds.bbci.co.uk/news/world/rss.xml", "BBC News", "world"),
}
_NEWS_HOSTS = ("nhk.or.jp", "news.web.nhk", "bbc.co.uk", "bbc.com")
_news_cache_lock = threading.Lock()
_news_cache = {"payload": None, "expires": 0.0}


def _news_safe_url(value: str) -> bool:
    try:
        parsed = _news_urlsplit(value.strip())
        hostname = (parsed.hostname or "").lower()
        return (parsed.scheme == "https" and
                any(hostname == domain or hostname.endswith("." + domain)
                    for domain in _NEWS_HOSTS))
    except (ValueError, AttributeError):
        return False


def _news_feed_items(feed_key):
    url, source, region = _NEWS_FEEDS[feed_key]
    req = _news_urlrequest.Request(url, headers={
        "User-Agent": "WITHLOG/1.0 (+RSS headline reader)",
        "Accept": "application/rss+xml, application/xml, text/xml;q=0.9",
    })
    try:
        with _news_urlrequest.urlopen(req, timeout=6) as response:
            # Enforce a strict payload size: external RSS is untrusted data.
            body = response.read(1500001)
    except (OSError, ValueError):
        # NHK operates both the newer NHK ONE feed and a legacy RSS endpoint.
        # Try the latter only when the new feed cannot be reached.
        if not url.startswith("https://news.web.nhk/n-data/conf/na/rss/"):
            raise
        legacy_url = url.replace("https://news.web.nhk/n-data/conf/na/rss/",
                                 "https://www.nhk.or.jp/rss/news/", 1)
        legacy_req = _news_urlrequest.Request(legacy_url, headers={
            "User-Agent": "Mozilla/5.0 (compatible; WITHLOG RSS reader)",
            "Accept": "application/rss+xml, application/xml, text/xml;q=0.9",
        })
        with _news_urlrequest.urlopen(legacy_req, timeout=6) as response:
            body = response.read(1500001)
    if len(body) > 1500000:
        raise ValueError("RSS payload too large")
    root = _news_etree.fromstring(body)
    result = []
    for item in root.findall("./channel/item")[:35]:
        title = (item.findtext("title") or "").strip()[:250]
        link = (item.findtext("link") or "").strip()
        if not title or not _news_safe_url(link):
            continue
        published_at = None
        try:
            value = item.findtext("pubDate") or item.findtext("{http://purl.org/dc/elements/1.1/}date")
            if value:
                dt = _news_parse_date(value)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                published_at = dt.astimezone(timezone.utc).isoformat()
        except (ValueError, TypeError, OverflowError):
            pass
        result.append({
            "id": _news_hashlib.sha256(link.encode("utf-8")).hexdigest()[:18],
            "title": title,
            "url": link,
            "source": source,
            "region": region,
            "published_at": published_at,
        })
    return result


@app.get("/api/news")
def get_withlog_news():
    """Recent Japanese headlines plus a small international digest. Cache 10m."""
    now = time.monotonic()
    with _news_cache_lock:
        if _news_cache["payload"] is not None and now < _news_cache["expires"]:
            return _news_cache["payload"]

        found = {}
        warnings = []
        with _NewsExecutor(max_workers=3) as pool:
            submitted = {pool.submit(_news_feed_items, key): key for key in _NEWS_FEEDS}
            for future in _news_completed(submitted):
                key = submitted[future]
                try:
                    found[key] = future.result()
                    if not found[key]:
                        warnings.append(key)
                except Exception as exc:
                    # Do not expose upstream HTML/error messages to the user.
                    print(f"[News feed unavailable] {key}: {type(exc).__name__}", flush=True)
                    found[key] = []
                    warnings.append(key)

        japanese = found.get("japan", [])
        international_ja = found.get("world_ja", [])
        international_en = found.get("world_en", [])
        international_ids = {entry["id"] for entry in international_ja}
        # NHK main headlines may overlap with its international feed.
        japanese = [item for item in japanese if item["id"] not in international_ids]
        japanese.sort(key=lambda item: item["published_at"] or "", reverse=True)
        international_ja.sort(key=lambda item: item["published_at"] or "", reverse=True)
        international_en.sort(key=lambda item: item["published_at"] or "", reverse=True)
        # Prioritise Japanese-language international coverage; BBC adds viewpoint.
        overseas = international_ja[:4] + international_en[:2]
        items = japanese[:12] + overseas[:6]
        payload = {
            "items": items,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "warnings": warnings,
            "stale": False,
        }
        # On provider downtime keep previously fetched real news rather than
        # inventing headlines. Mark that response clearly as stale.
        previous = _news_cache["payload"]
        if not items and previous and previous.get("items"):
            payload = dict(previous)
            payload["stale"] = True
            payload["warnings"] = list(set(warnings + previous.get("warnings", [])))
        _news_cache["payload"] = payload
        _news_cache["expires"] = time.monotonic() + (600 if items else 60)
        return payload


# --- WITHLOG Flight Tracker (ADSB.lol open data, ODbL 1.0) ---
# The provider requests production operators to contact them first. Keep this
# read-only endpoint small, fixed-region, cached and non-critical to the app.
import math as _flight_math
import urllib.request as _flight_request
import urllib.error as _flight_error

_FLIGHT_REGIONS = {
    "tokyo": {"name": "東京・羽田／成田", "latitude": 35.65, "longitude": 139.81, "radius_nm": 120},
    "osaka": {"name": "大阪・関西", "latitude": 34.60, "longitude": 135.25, "radius_nm": 120},
    "chitose": {"name": "北海道・新千歳", "latitude": 42.79, "longitude": 141.69, "radius_nm": 120},
    "seoul": {"name": "ソウル・仁川／金浦", "latitude": 37.48, "longitude": 126.67, "radius_nm": 120},
    "busan": {"name": "釜山・金海", "latitude": 35.18, "longitude": 128.94, "radius_nm": 120},
    "okinawa": {"name": "沖縄・那覇", "latitude": 26.21, "longitude": 127.67, "radius_nm": 120},
    "london": {"name": "ロンドン・ヒースロー", "latitude": 51.47, "longitude": -0.4543, "radius_nm": 120},
    "paris": {"name": "パリ・シャルル・ド・ゴール", "latitude": 49.0097, "longitude": 2.5479, "radius_nm": 120},
    "frankfurt": {"name": "フランクフルト", "latitude": 50.0379, "longitude": 8.5622, "radius_nm": 120},
    "istanbul": {"name": "イスタンブール", "latitude": 41.2753, "longitude": 28.7519, "radius_nm": 120},
    "newyork": {"name": "ニューヨーク・JFK", "latitude": 40.6413, "longitude": -73.7781, "radius_nm": 120},
    "losangeles": {"name": "ロサンゼルス・LAX", "latitude": 33.9416, "longitude": -118.4085, "radius_nm": 120},
    "chicago": {"name": "シカゴ・オヘア", "latitude": 41.9742, "longitude": -87.9073, "radius_nm": 120},
    "toronto": {"name": "トロント・ピアソン", "latitude": 43.6777, "longitude": -79.6248, "radius_nm": 120},
    "saopaulo": {"name": "サンパウロ・グアルーリョス", "latitude": -23.4356, "longitude": -46.4731, "radius_nm": 120},
    "buenosaires": {"name": "ブエノスアイレス・エセイサ", "latitude": -34.8222, "longitude": -58.5358, "radius_nm": 120},
    "johannesburg": {"name": "ヨハネスブルグ・ORタンボ", "latitude": -26.1392, "longitude": 28.246, "radius_nm": 120},
    "cairo": {"name": "カイロ", "latitude": 30.1219, "longitude": 31.4056, "radius_nm": 120},
    "sydney": {"name": "シドニー", "latitude": -33.9399, "longitude": 151.1753, "radius_nm": 120},
    "melbourne": {"name": "メルボルン", "latitude": -37.669, "longitude": 144.841, "radius_nm": 120},
    "auckland": {"name": "オークランド", "latitude": -37.0082, "longitude": 174.785, "radius_nm": 120},
}
_FLIGHT_TTL = 180.0  # 3-minute shared cache reduces IP-based provider quota usage.
_FLIGHT_ERROR_TTL = 20.0
_FLIGHT_STALE_MAX_AGE = 60 * 60
_flight_provider_pause_until = 0.0
_flight_backup_pause_until = 0.0
_flight_provider_lock = threading.Lock()
_flight_next_request_at = 0.0
_flight_backup_next_request_at = 0.0
_flight_cache = {}
_flight_locks = {key: threading.Lock() for key in _FLIGHT_REGIONS}


def _flight_number(value):
    try:
        number = float(value)
        return number if _flight_math.isfinite(number) else None
    except (ValueError, TypeError):
        return None


def _flight_distance_nm(lat1, lon1, lat2, lon2):
    r1, r2 = _flight_math.radians(lat1), _flight_math.radians(lat2)
    dlat = r2 - r1
    dlon = _flight_math.radians(lon2 - lon1)
    value = _flight_math.sin(dlat/2)**2 + _flight_math.cos(r1)*_flight_math.cos(r2)*_flight_math.sin(dlon/2)**2
    return 3440.065 * 2 * _flight_math.asin(min(1.0, _flight_math.sqrt(max(0.0, value))))


def _flight_parse_aircraft(data, region):
    records = data.get("ac") if isinstance(data, dict) else None
    if not isinstance(records, list):
        raise ValueError("Invalid ADS-B response")
    flights = []
    for row in records[:1500]:
        if not isinstance(row, dict):
            continue
        latitude, longitude = _flight_number(row.get("lat")), _flight_number(row.get("lon"))
        seen = _flight_number(row.get("seen_pos"))
        if latitude is None or longitude is None or not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
            continue
        if seen is not None and (seen < 0 or seen > 90):
            continue
        distance = _flight_distance_nm(region["latitude"], region["longitude"], latitude, longitude)
        if distance > region["radius_nm"] + 2:
            continue
        icao = str(row.get("hex") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{6}", icao):
            continue
        altitude_ft = _flight_number(row.get("alt_baro"))
        if altitude_ft is None:
            altitude_ft = _flight_number(row.get("alt_geom"))
        groundspeed = _flight_number(row.get("gs"))
        heading = _flight_number(row.get("track"))
        callsign = str(row.get("flight") or "").strip()[:14]
        registration = str(row.get("r") or "").strip()[:16]
        aircraft_type = str(row.get("t") or "").strip()[:12]
        flights.append({
            "icao": icao,
            "callsign": callsign or None,
            "registration": registration or None,
            "aircraft_type": aircraft_type or None,
            "latitude": round(latitude, 5), "longitude": round(longitude, 5),
            "altitude_m": round(altitude_ft * 0.3048) if altitude_ft is not None else None,
            "speed_kmh": round(groundspeed * 1.852) if groundspeed is not None else None,
            "heading": round(heading % 360) if heading is not None else None,
            "on_ground": row.get("alt_baro") == "ground",
            "distance_km": round(distance * 1.852, 1),
            "age_seconds": round(seen) if seen is not None else None,
        })
    flights.sort(key=lambda item: item["distance_km"])
    return flights[:250]


def _flight_fetch(region, provider="ADSB.lol"):
    """Fetch from a documented feed; a backup is strictly opt-in."""
    if provider == "adsb.fi":
        # adsb.fi is PERSONAL/NONCOMMERCIAL ONLY and requires attribution.
        # Enable only after verifying that the deployment satisfies its terms.
        url = ("https://opendata.adsb.fi/api/v3/lat/"
               f"{region['latitude']}/lon/{region['longitude']}/dist/{region['radius_nm']}")
    else:
        url = ("https://api.adsb.lol/v2/point/"
               f"{region['latitude']}/{region['longitude']}/{region['radius_nm']}")
    headers = {"Accept": "application/json", "User-Agent": "WITHLOG-flight-tracker/1.1"}
    if provider == "ADSB.lol":
        key = os.getenv("ADSB_LOL_API_KEY", "").strip()
        if key:
            headers["x-api-key"] = key
    req = _flight_request.Request(url, headers=headers)
    with _flight_request.urlopen(req, timeout=11) as response:
        if response.status != 200:
            raise ValueError("Unexpected flight provider status")
        raw = response.read(4000001)
    if len(raw) > 4000000:
        raise ValueError("Flight response too large")
    data = json.loads(raw)
    if isinstance(data, dict) and "ac" not in data and isinstance(data.get("aircraft"), list):
        data = {"ac": data["aircraft"]}
    return _flight_parse_aircraft(data, region)


def _flight_throttled_fetch(region, provider):
    """Serialize upstream calls across ALL regions, not just within one city."""
    global _flight_next_request_at, _flight_backup_next_request_at
    with _flight_provider_lock:
        now = time.monotonic()
        next_at = (_flight_backup_next_request_at if provider == "adsb.fi"
                   else _flight_next_request_at)
        if now < next_at:
            time.sleep(next_at - now)
            now = time.monotonic()
        if provider == "adsb.fi":
            _flight_backup_next_request_at = now + 2.0
        else:
            _flight_next_request_at = now + 2.0
    return _flight_fetch(region, provider)


def _flight_http_pause(exc, provider):
    global _flight_provider_pause_until, _flight_backup_pause_until
    if exc.code not in (401, 403, 429):
        return
    retry = exc.headers.get("Retry-After", "")
    try:
        seconds = max(120, min(1800, int(retry)))
    except (TypeError, ValueError):
        seconds = 900 if exc.code in (401, 403) else 300
    if provider == "adsb.fi":
        _flight_backup_pause_until = max(_flight_backup_pause_until, time.monotonic() + seconds)
    else:
        _flight_provider_pause_until = max(_flight_provider_pause_until, time.monotonic() + seconds)


@app.get("/api/flights")
def get_withlog_flights(region: str = Query("tokyo", max_length=20)):
    """Nearby aircraft. Keep last known positions when the upstream is unavailable."""
    global _flight_provider_pause_until
    if region not in _FLIGHT_REGIONS:
        raise HTTPException(status_code=400, detail="対応していないエリアです")
    area = _FLIGHT_REGIONS[region]
    with _flight_locks[region]:
        now = time.monotonic()
        entry = _flight_cache.get(region)
        if entry and now < entry["expires"]:
            return dict(entry["payload"])

        # Respect provider limits. An independent backup must be explicitly
        # enabled only for PERSONAL, NONCOMMERCIAL deployments of WITHLOG.
        providers = ["ADSB.lol"]
        if os.getenv("WITHLOG_ADSBFI_NONCOMMERCIAL", "").strip() == "1":
            providers.append("adsb.fi")
        errors = []
        for provider in providers:
            pause_until = (_flight_backup_pause_until if provider == "adsb.fi"
                           else _flight_provider_pause_until)
            if time.monotonic() < pause_until:
                errors.append(f"{provider}: paused")
                continue
            try:
                flights = _flight_throttled_fetch(area, provider)
                payload = {
                    "region": region, "region_name": area["name"],
                    "center": {"latitude": area["latitude"], "longitude": area["longitude"]},
                    "radius_nm": area["radius_nm"], "flights": flights,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "stale": False, "warning": None, "provider": provider,
                }
                _flight_cache[region] = {
                    "payload": payload, "expires": time.monotonic() + _FLIGHT_TTL,
                    "success_at": time.monotonic(),
                }
                return payload
            except _flight_error.HTTPError as exc:
                _flight_http_pause(exc, provider)
                errors.append(f"{provider}: HTTP {exc.code}")
                print(f"[Flight upstream HTTP] provider={provider} status={exc.code} region={region}", flush=True)
            except Exception as exc:
                errors.append(f"{provider}: {type(exc).__name__}")
                print(f"[Flight unavailable] provider={provider} {type(exc).__name__} region={region}", flush=True)

        if entry and entry.get("success_at") is not None and now - entry["success_at"] <= _FLIGHT_STALE_MAX_AGE:
            payload = dict(entry["payload"])
            payload["stale"] = True
            payload["warning"] = "最新データを取得できないため、前回受信した航空機の位置を表示しています（現在位置ではありません）。"
            _flight_cache[region] = {**entry, "payload": payload, "expires": time.monotonic() + _FLIGHT_ERROR_TTL}
            return payload

        payload = {
            "region": region, "region_name": area["name"],
            "center": {"latitude": area["latitude"], "longitude": area["longitude"]},
            "radius_nm": area["radius_nm"], "flights": [],
            "updated_at": None, "stale": True,
            "warning": "航空機の位置情報を取得できませんでした。しばらくしてから再度お試しください。",
            "provider": "ADSB.lol",
            "provider_errors": errors,
        }
        # Don't treat a failure as a successful empty region.
        _flight_cache[region] = {"payload": payload, "expires": time.monotonic() + _FLIGHT_ERROR_TTL}
        return payload


# --- WITHLOG LIVE TRENDS: Google Trending Now RSS (read-only, cached). ---
# RSS is a selection of recently started trends, not a ranked top-ten chart.
from urllib.parse import quote as _trends_quote

_TRENDS_REGIONS = {"JP": "日本", "US": "アメリカ", "KR": "韓国", "GB": "イギリス", "AU": "オーストラリア"}
_TRENDS_NS = "https://trends.google.com/trending/rss"
_trends_cache_lock = threading.Lock()
_trends_cache = {}  # region -> {payload, expires}


def _fetch_trending_rss(region: str):
    url = f"https://trends.google.com/trending/rss?geo={region}"
    req = _news_urlrequest.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; WITHLOG/1.0; trends display)",
        "Accept": "application/rss+xml, application/xml, text/xml;q=0.9",
    })
    with _news_urlrequest.urlopen(req, timeout=9) as response:
        body = response.read(1000001)
    if len(body) > 1000000:
        raise ValueError("Trends RSS exceeds size limit")
    root = _news_etree.fromstring(body)
    items = []
    for node in root.findall("./channel/item")[:12]:
        title = (node.findtext("title") or "").strip()[:130]
        if not title:
            continue
        traffic = (node.findtext(f"{{{_TRENDS_NS}}}approx_traffic") or "").strip()[:32]
        published = None
        date_text = node.findtext("pubDate")
        if date_text:
            try:
                published = _news_parse_date(date_text).astimezone(timezone.utc).isoformat()
            except (ValueError, TypeError, OverflowError):
                pass
        related = []
        for n in node.findall(f"{{{_TRENDS_NS}}}news_item")[:3]:
            article_url = (n.findtext(f"{{{_TRENDS_NS}}}news_item_url") or "").strip()
            if not article_url.startswith("https://") or len(article_url) > 1500:
                continue
            related.append({
                "title": (n.findtext(f"{{{_TRENDS_NS}}}news_item_title") or "関連ニュース").strip()[:180],
                "source": (n.findtext(f"{{{_TRENDS_NS}}}news_item_source") or "").strip()[:70],
                "url": article_url,
            })
        items.append({
            "title": title, "approx_traffic": traffic, "published_at": published,
            "explore_url": f"https://trends.google.com/trending?geo={region}",
            "search_url": "https://www.google.com/search?q=" + _trends_quote(title),
            "articles": related,
        })
    return items


@app.get("/api/trends")
def get_live_trends(region: str = "JP"):
    region = (region or "JP").upper().strip()
    if region not in _TRENDS_REGIONS:
        raise HTTPException(status_code=400, detail="対象地域を選択してください。")
    now = time.monotonic()
    with _trends_cache_lock:
        prior = _trends_cache.get(region)
        if prior and now < prior["expires"]:
            return prior["payload"]
        try:
            items = _fetch_trending_rss(region)
            if not items:
                raise ValueError("Empty trends RSS")
            payload = {
                "region": region, "region_name": _TRENDS_REGIONS[region],
                "items": items, "updated_at": datetime.now(timezone.utc).isoformat(),
                "stale": False, "source": "Google Trends Trending Now RSS",
            }
            ttl = 600
        except Exception as exc:
            print(f"[Trends fetch unavailable] {region}: {type(exc).__name__}", flush=True)
            if prior and prior["payload"].get("items"):
                payload = dict(prior["payload"])
                payload["stale"] = True
            else:
                payload = {"region": region, "region_name": _TRENDS_REGIONS[region],
                           "items": [], "updated_at": None, "stale": True,
                           "source": "Google Trends Trending Now RSS"}
            ttl = 90
        _trends_cache[region] = {"payload": payload, "expires": time.monotonic() + ttl}
        return payload


# --- WITHLOG MUSIC TRENDS: public Apple Music Marketing Tools charts. ---
# Country-specific Apple Music rankings, not a global/all-platform ranking.
# Cache upstream responses to avoid excessive requests and preserve last good data.
_MUSIC_CHART_REGIONS = {"JP": "日本", "KR": "韓国", "US": "アメリカ"}
_music_chart_lock = threading.Lock()
_music_chart_cache = {}


def _fetch_music_chart(region: str):
    country = region.lower()
    url = f"https://rss.marketingtools.apple.com/api/v2/{country}/music/most-played/50/songs.json"
    req = _news_urlrequest.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; WITHLOG/1.0; music chart reader)",
        "Accept": "application/json",
    })
    with _news_urlrequest.urlopen(req, timeout=12) as response:
        body = response.read(1200001)
    if len(body) > 1200000:
        raise ValueError("Music chart exceeds size limit")
    source = json.loads(body.decode("utf-8"))
    tracks = (source.get("feed") or {}).get("results") or []
    items = []
    for entry in tracks[:50]:
        title = str(entry.get("name") or "").strip()[:180]
        artist = str(entry.get("artistName") or "").strip()[:180]
        if not title or not artist:
            continue
        link = str(entry.get("url") or "").strip()
        artwork = str(entry.get("artworkUrl100") or "").strip()
        # Only expose HTTPS Apple-owned destinations and image CDN URLs.
        if not (link.startswith("https://music.apple.com/") or link.startswith("https://itunes.apple.com/")):
            link = ""
        artwork_host = (_news_urlsplit(artwork).hostname or "").lower() if artwork.startswith("https://") else ""
        if not (artwork_host == "mzstatic.com" or artwork_host.endswith(".mzstatic.com")
                or artwork_host == "apple.com" or artwork_host.endswith(".apple.com")):
            artwork = ""
        items.append({
            "rank": len(items) + 1,
            "title": title,
            "artist": artist,
            "artwork_url": artwork,
            "apple_music_url": link,
            "album": str(entry.get("collectionName") or "").strip()[:180],
            "release_date": str(entry.get("releaseDate") or "")[:20],
        })
    return items


@app.get("/api/music/trending")
def get_music_trending(region: str = "JP"):
    region = (region or "JP").upper().strip()
    if region not in _MUSIC_CHART_REGIONS:
        raise HTTPException(status_code=400, detail="地域を選択してください。")
    now = time.monotonic()
    with _music_chart_lock:
        prior = _music_chart_cache.get(region)
        if prior and now < prior["expires"]:
            return prior["payload"]
        try:
            tracks = _fetch_music_chart(region)
            if not tracks:
                raise ValueError("Empty Apple Music chart")
            payload = {
                "region": region, "region_name": _MUSIC_CHART_REGIONS[region],
                "items": tracks, "updated_at": datetime.now(timezone.utc).isoformat(),
                "stale": False, "source": "Apple Music Marketing Tools RSS",
            }
            ttl = 1800
        except Exception as exc:
            print(f"[Music charts unavailable] {region}: {type(exc).__name__}", flush=True)
            if prior and prior["payload"].get("items"):
                payload = dict(prior["payload"])
                payload["stale"] = True
            else:
                payload = {
                    "region": region, "region_name": _MUSIC_CHART_REGIONS[region],
                    "items": [], "updated_at": None, "stale": True,
                    "source": "Apple Music Marketing Tools RSS",
                }
            ttl = 120
        _music_chart_cache[region] = {"payload": payload, "expires": time.monotonic() + ttl}
        return payload


# --- TRIP: account-private itineraries; no changes to existing posts or tables ---
import json as _trip_json
from sqlalchemy import text as _trip_sql
from datetime import date as _trip_date

class TripPlanIn(BaseModel):
    title: str
    destination: str
    start_date: _trip_date
    end_date: _trip_date
    stops: List[dict] = []
    destination_location: Optional[dict] = None

_trip_schema_lock = threading.Lock()
_trip_schema_ready = False

def _trip_ensure_schema():
    global _trip_schema_ready
    if _trip_schema_ready:
        return
    with _trip_schema_lock:
        if _trip_schema_ready:
            return
        with engine.begin() as conn:
            conn.execute(_trip_sql("""
                CREATE TABLE IF NOT EXISTS withlog_trip_plans (
                    id UUID PRIMARY KEY,
                    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    title VARCHAR(100) NOT NULL,
                    destination VARCHAR(150) NOT NULL,
                    start_date DATE NOT NULL,
                    end_date DATE NOT NULL,
                    payload TEXT NOT NULL DEFAULT '{}',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """))
            conn.execute(_trip_sql("""CREATE INDEX IF NOT EXISTS idx_withlog_trip_owner ON withlog_trip_plans(user_id, updated_at DESC)"""))
        _trip_schema_ready = True

def _trip_normalize(payload: TripPlanIn):
    if not payload.title.strip() or len(payload.title.strip()) > 100:
        raise HTTPException(status_code=400, detail="タイトルは100文字以内で入力してください。")
    if not payload.destination.strip() or len(payload.destination.strip()) > 150:
        raise HTTPException(status_code=400, detail="行き先は150文字以内で入力してください。")
    duration = (payload.end_date - payload.start_date).days
    if duration < 0 or duration > 20:
        raise HTTPException(status_code=400, detail="旅行日程は1日から21日までです。")
    if len(payload.stops) > 30:
        raise HTTPException(status_code=400, detail="訪問スポットは30件以内にしてください。")
    clean_stops = []
    for stop in payload.stops:
        if not isinstance(stop, dict):
            raise HTTPException(status_code=400, detail="スポットの内容が正しくありません。")
        try:
            lat, lon = float(stop.get("lat")), float(stop.get("lon"))
            stop_date = _trip_date.fromisoformat(str(stop.get("date", "")))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="スポットの位置情報が正しくありません。")
        if not (-90 <= lat <= 90 and -180 <= lon <= 180) or not(payload.start_date <= stop_date <= payload.end_date):
            raise HTTPException(status_code=400, detail="スポットの座標または日付が旅行日程外です。")
        name = str(stop.get("name") or "").strip()[:140]
        if not name:
            raise HTTPException(status_code=400, detail="スポット名を入力してください。")
        clean_stops.append({
            "id": str(stop.get("id") or uuid.uuid4())[:80],
            "date": stop_date.isoformat(), "name": name,
            "subtitle": str(stop.get("subtitle") or "")[:160],
            "lat": lat, "lon": lon,
        })
    location = None
    if isinstance(payload.destination_location, dict):
        try:
            lat, lon = float(payload.destination_location.get("lat")), float(payload.destination_location.get("lon"))
            if -90 <= lat <= 90 and -180 <= lon <= 180:
                location = {"lat": lat, "lon": lon}
        except (TypeError, ValueError):
            pass
    return {
        "title": payload.title.strip(), "destination": payload.destination.strip(),
        "start_date": payload.start_date.isoformat(), "end_date": payload.end_date.isoformat(),
        "stops": clean_stops, "destination_location": location,
    }

def _trip_row(row):
    data = _trip_json.loads(row["payload"])
    return {"id": str(row["id"]), "title": row["title"], "destination": row["destination"],
            "start_date": row["start_date"].isoformat(), "end_date": row["end_date"].isoformat(),
            "stops": data.get("stops", []), "destination_location": data.get("destination_location"),
            "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None}

@app.get("/api/trips")
def trip_list(current_user: User = Depends(require_current_user), db: Session = Depends(get_db)):
    _trip_ensure_schema()
    rows = db.execute(_trip_sql("""SELECT id,title,destination,start_date,end_date,payload,updated_at
        FROM withlog_trip_plans WHERE user_id=:uid ORDER BY updated_at DESC LIMIT 30"""),
        {"uid": current_user.id}).mappings().all()
    return {"items": [_trip_row(row) for row in rows]}

@app.post("/api/trips", status_code=201)
def trip_create(payload: TripPlanIn, current_user: User = Depends(require_current_user), db: Session = Depends(get_db)):
    _trip_ensure_schema()
    item = _trip_normalize(payload)
    total = db.execute(_trip_sql("SELECT COUNT(*) FROM withlog_trip_plans WHERE user_id=:uid"), {"uid": current_user.id}).scalar()
    if total >= 30:
        raise HTTPException(status_code=400, detail="旅行プランは30件まで保存できます。")
    uid = uuid.uuid4()
    db.execute(_trip_sql("""INSERT INTO withlog_trip_plans
        (id,user_id,title,destination,start_date,end_date,payload)
        VALUES (:id,:uid,:title,:destination,:start_date,:end_date,:payload)"""),
        {"id":uid,"uid":current_user.id, "title":item["title"], "destination":item["destination"],
         "start_date":item["start_date"], "end_date":item["end_date"], "payload":_trip_json.dumps(item,ensure_ascii=False)})
    db.commit()
    row = db.execute(_trip_sql("SELECT * FROM withlog_trip_plans WHERE id=:id AND user_id=:uid"), {"id":uid,"uid":current_user.id}).mappings().first()
    return _trip_row(row)

@app.put("/api/trips/{trip_id}")
def trip_update(trip_id: uuid.UUID, payload: TripPlanIn,
                current_user: User = Depends(require_current_user), db: Session = Depends(get_db)):
    _trip_ensure_schema()
    item = _trip_normalize(payload)
    result=db.execute(_trip_sql("""UPDATE withlog_trip_plans
        SET title=:title,destination=:destination,start_date=:start_date,end_date=:end_date,
            payload=:payload,updated_at=CURRENT_TIMESTAMP
        WHERE id=:id AND user_id=:uid"""),
        {"id":trip_id,"uid":current_user.id,"title":item["title"],"destination":item["destination"],
         "start_date":item["start_date"],"end_date":item["end_date"],"payload":_trip_json.dumps(item,ensure_ascii=False)})
    if not result.rowcount:
        db.rollback()
        raise HTTPException(status_code=404, detail="旅行プランが見つかりません。")
    db.commit()
    row=db.execute(_trip_sql("SELECT * FROM withlog_trip_plans WHERE id=:id AND user_id=:uid"),{"id":trip_id,"uid":current_user.id}).mappings().first()
    return _trip_row(row)

@app.delete("/api/trips/{trip_id}", status_code=204)
def trip_delete(trip_id: uuid.UUID, current_user: User = Depends(require_current_user), db: Session = Depends(get_db)):
    _trip_ensure_schema()
    result=db.execute(_trip_sql("DELETE FROM withlog_trip_plans WHERE id=:id AND user_id=:uid"),
                      {"id":trip_id,"uid":current_user.id})
    if not result.rowcount:
        db.rollback()
        raise HTTPException(status_code=404, detail="旅行プランが見つかりません。")
    db.commit()
    return Response(status_code=204)


# --- TRIP place lookup: user-initiated search only; comply with Nominatim policy ---
import urllib.parse as _trip_urlparse
import urllib.request as _trip_urlrequest
_trip_geo_lock = threading.Lock()
_trip_geo_cache = {}
_trip_geo_last_request = 0.0

@app.get("/api/trips/places")
def trip_search_places(q: str = Query(..., min_length=2, max_length=120),
                       current_user: User = Depends(require_current_user)):
    global _trip_geo_last_request
    key = q.strip()
    if len(key) < 2:
        return {"items": []}
    now = time.monotonic()
    with _trip_geo_lock:
        stored = _trip_geo_cache.get(key.lower())
        if stored and now - stored[0] < 86400:
            return {"items": stored[1]}
        # Public Nominatim requires no more than one request per second, globally.
        pause = 1.1 - (time.monotonic() - _trip_geo_last_request)
        if pause > 0:
            time.sleep(pause)
        _trip_geo_last_request = time.monotonic()
        params = _trip_urlparse.urlencode({"q": key, "format": "jsonv2", "limit": 6,
                                           "accept-language": "ja"})
        url = "https://nominatim.openstreetmap.org/search?" + params
        req = _trip_urlrequest.Request(url, headers={
            "User-Agent": "WITHLOG-TripPlanner/1.0 (app support: https://github.com/OKEYARUI-724/diary-app-4)",
            "Accept": "application/json", "Accept-Language": "ja",
        })
        try:
            with _trip_urlrequest.urlopen(req, timeout=9) as response:
                body = response.read(150001)
            if len(body)>150000:
                raise ValueError("Response too large")
            raw = _trip_json.loads(body)
            items = []
            for place in raw[:6]:
                try:
                    lat,lon=float(place.get("lat")),float(place.get("lon"))
                except (ValueError,TypeError):
                    continue
                if -90<=lat<=90 and -180<=lon<=180:
                    items.append({"name":str(place.get("name") or place.get("display_name") or "場所")[:140],
                                  "subtitle":str(place.get("display_name") or "")[:160],
                                  "lat":lat,"lon":lon})
        except Exception as exc:
            print(f"[TRIP geocoding unavailable] {type(exc).__name__}", flush=True)
            raise HTTPException(status_code=502, detail="場所を検索できませんでした。しばらくしてからお試しください。")
        if len(_trip_geo_cache)>300:
            _trip_geo_cache.clear()
        _trip_geo_cache[key.lower()] = (time.monotonic(), items)
        return {"items": items}


# WITHLOG TRAFFIC: ODPT railway operation information.
# Configure ODPT_API_KEY only in the server environment, never in frontend JavaScript.
import urllib.request as _traffic_urlreq
import urllib.parse as _traffic_urlparse
from urllib.error import HTTPError as _TrafficHTTPError, URLError as _TrafficURLError
from datetime import datetime as _traffic_datetime, timezone as _traffic_timezone

_traffic_cache_lock = threading.Lock()
_traffic_cache = {"when": 0.0, "items": [], "updated_at": None, "state": "unconfigured"}
_TRAFFIC_TTL = 120

def _traffic_label(v):
    if isinstance(v, dict):
        return str(v.get('ja') or v.get('en') or '')[:750]
    return str(v or '')[:750]


def _traffic_convert(raw):
    items=[]
    if not isinstance(raw, list):
        raise ValueError('Unexpected ODPT response')
    for rec in raw[:300]:
        if not isinstance(rec, dict):
            continue
        info = _traffic_label(rec.get('odpt:trainInformationText'))
        railway = _traffic_label(rec.get('odpt:railway'))
        operator = _traffic_label(rec.get('odpt:operator'))
        if not railway and not operator:
            continue
        warnings = ('遅延', '見合わせ', '運休', '中止', '変更', '支障', '再開', '事故', '運転調整', '運転を取りやめ')
        items.append({
            'railway': railway, 'operator': operator,
            'text': info, 'date': str(rec.get('dc:date') or rec.get('odpt:timeOfOrigin') or '')[:40],
            'warning': any(word in info for word in warnings),
        })
    return items


@app.get('/api/traffic/rail')
def get_traffic_rail(refresh: bool = False):
    key = os.getenv('ODPT_API_KEY', '').strip()
    if not key:
        return {'state': 'unconfigured', 'items': [], 'updated_at': None}
    now = time.monotonic()
    with _traffic_cache_lock:
        previous = dict(_traffic_cache)
        # User refresh still respects the global upstream rate limit.
        if now - previous['when'] < _TRAFFIC_TTL:
            return {'state': previous['state'], 'items': previous['items'], 'updated_at': previous['updated_at']}
        # Lock also prevents several users from simultaneously calling the upstream.
        params = _traffic_urlparse.urlencode({'acl:consumerKey': key})
        url = 'https://api.odpt.org/api/v4/odpt:TrainInformation?' + params
        try:
            req = _traffic_urlreq.Request(url, headers={'Accept': 'application/json', 'User-Agent': 'WITHLOG/1.0'})
            with _traffic_urlreq.urlopen(req, timeout=10) as resp:
                body = resp.read(600001)
            if len(body) > 600000:
                raise ValueError('ODPT response too large')
            items = _traffic_convert(json.loads(body))
            current = _traffic_datetime.now(_traffic_timezone.utc).isoformat()
            _traffic_cache.update(when=time.monotonic(), items=items, updated_at=current, state='ready')
        except (_TrafficHTTPError, _TrafficURLError, ValueError, TimeoutError, OSError, json.JSONDecodeError) as err:
            # Do not log request URLs: they include the private ODPT consumer key.
            code = getattr(err, 'code', None)
            failure = ('auth_error' if code == 401 else 'forbidden' if code == 403
                       else 'stale' if previous['updated_at'] else 'error')
            print(f'[TRAFFIC ODPT] {type(err).__name__} status={code or "n/a"}', flush=True)
            _traffic_cache.update(when=time.monotonic(), state=failure)
        return {'state': _traffic_cache['state'], 'items': _traffic_cache['items'], 'updated_at': _traffic_cache['updated_at']}


@app.get('/api/traffic/odpt/status')
def get_traffic_odpt_status():
    """Check ODPT railway access without exposing the consumer key or raw responses."""
    if not os.getenv('ODPT_API_KEY', '').strip():
        return {'configured': False, 'state': 'unconfigured', 'train_information_count': 0,
                'updated_at': None, 'message': 'RenderにODPT_API_KEYを登録してください。'}
    result = get_traffic_rail()
    state = result['state']
    messages = {
        'ready': 'ODPTとの通信・認証に成功しました。取得件数はデータ公開状況によって変わります。',
        'stale': '現在の取得に失敗したため、前回のデータを保持しています。',
        'auth_error': 'ODPTが認証エラー(401)を返しました。キーをご確認ください。',
        'forbidden': 'ODPTが権限エラー(403)を返しました。アカウントの利用権限をご確認ください。',
        'error': 'ODPTの取得に失敗しました。時間をおいて再試行してください。',
        'unconfigured': 'RenderにODPT_API_KEYを登録してください。',
    }
    return {'configured': True, 'state': state,
            'train_information_count': len(result.get('items') or []),
            'updated_at': result.get('updated_at'),
            'message': messages.get(state, '状態を確認できませんでした。')}

# ODPT bus stop and timetable search. This remains separate from OSM/GTFS.
# Query only a specific named stop, avoiding whole-network downloads.
_odpt_bus_lock = threading.Lock()
_odpt_bus_cache = {}
_ODPT_BUS_TTL = 600


def _odpt_bus_fetch(kind, filters):
    key = os.getenv('ODPT_API_KEY', '').strip()
    if not key:
        return 'unconfigured', []
    if kind not in ('BusstopPole', 'BusstopPoleTimetable', 'BusroutePattern'):
        return 'error', []
    cache_key = (kind, tuple(sorted(filters.items())))
    with _odpt_bus_lock:
        existing = _odpt_bus_cache.get(cache_key)
        if existing and time.monotonic() - existing[0] < _ODPT_BUS_TTL:
            return existing[1], existing[2]
        params = _traffic_urlparse.urlencode({**filters, 'acl:consumerKey': key})
        request = _traffic_urlreq.Request(
            'https://api.odpt.org/api/v4/odpt:' + kind + '?' + params,
            headers={'Accept': 'application/json', 'User-Agent': 'WITHLOG/1.0'})
        try:
            with _traffic_urlreq.urlopen(request, timeout=12) as resp:
                raw = resp.read(3000001)
            if len(raw) > 3000000:
                raise ValueError('Response limit exceeded')
            result = json.loads(raw)
            if not isinstance(result, list):
                raise ValueError('Unexpected ODPT bus response')
            state = 'ready'
        except (_TrafficHTTPError, _TrafficURLError, ValueError, TimeoutError, OSError) as exc:
            code = getattr(exc, 'code', None)
            state = 'auth_error' if code == 401 else 'forbidden' if code == 403 else 'error'
            result = []
            # Never log the request URL: it contains the consumer key.
            print(f'[ODPT BUS] {kind}: {type(exc).__name__} status={code or "n/a"}', flush=True)
        if len(_odpt_bus_cache) > 100:
            _odpt_bus_cache.clear()
        _odpt_bus_cache[cache_key] = (time.monotonic(), state, result)
        return state, result


def _odpt_bus_operator_name(value):
    """Translate recognized ODPT operator identifiers without guessing others."""
    names = {
        'odpt.Operator:Toei': '東京都交通局（都営バス）',
        'odpt.Operator:TokyuBus': '東急バス',
        'odpt.Operator:KeioBus': '京王バス',
        'odpt.Operator:SeibuBus': '西武バス',
        'odpt.Operator:KokusaiKogyoBus': '国際興業バス',
    }
    if isinstance(value, list):
        return '・'.join(dict.fromkeys(_odpt_bus_operator_name(v) for v in value if v))
    if isinstance(value, dict):
        return str(value.get('ja') or value.get('en') or '')[:160]
    raw = str(value or '')
    return names.get(raw, raw.replace('odpt.Operator:', '') if raw.startswith('odpt.Operator:') else raw)[:160]


def _odpt_bus_calendar_label(value):
    """Only assign common day names where the ODPT identifier is unambiguous."""
    standard = {
        'Weekday': '平日（祝日などを除く）',
        'Saturday': '土曜日',
        'Sunday': '日曜日',
        'Holiday': '休日',
        'SaturdayHoliday': '土休日',
        'SundayHoliday': '日曜・休日',
    }
    raw = str(value or '')
    tail = raw.removeprefix('odpt.Calendar:')
    if tail in standard:
        return standard[tail], 'standard'
    if tail.startswith('Specific.'):
        return '事業者独自の運行日区分（要確認）', 'specific'
    return '運行日区分未確認', 'unknown'


def _odpt_bus_text(v):
    if isinstance(v, dict):
        return str(v.get('ja') or v.get('en') or '')[:160]
    return str(v or '')[:160]


@app.get('/api/traffic/bus/odpt/stops')
def get_odpt_bus_stops(q: str = Query(..., min_length=2, max_length=80)):
    name = q.strip()
    if not name:
        raise HTTPException(400, '停留所名を入力してください')
    state, raw = _odpt_bus_fetch('BusstopPole', {'dc:title': name})
    stops = []
    for record in raw[:200]:
        if not isinstance(record, dict):
            continue
        stop_id = str(record.get('owl:sameAs') or '')
        if not stop_id.startswith('odpt.BusstopPole:'):
            continue
        title = _odpt_bus_text(record.get('dc:title'))
        if not title:
            continue
        stops.append({
            'id': stop_id, 'name': title,
            'operator': _odpt_bus_operator_name(record.get('odpt:operator')),
            'pole_number': _odpt_bus_text(record.get('odpt:busstopPoleNumber')),
            'lat': record.get('geo:lat') if isinstance(record.get('geo:lat'), (int, float)) else None,
            'lon': record.get('geo:long') if isinstance(record.get('geo:long'), (int, float)) else None,
        })
    return {'state': state, 'items': stops, 'source': 'ODPT',
            'note': 'ODPTに登録された停留所のみ検索できます。全事業者を網羅するものではありません。'}


@app.get('/api/traffic/bus/odpt/timetable')
def get_odpt_bus_timetable(pole_id: str = Query(..., max_length=220)):
    if not re.fullmatch(r'odpt\.BusstopPole:[A-Za-z0-9_.:-]+', pole_id):
        raise HTTPException(400, '停留所IDが不正です')
    state, raw = _odpt_bus_fetch('BusstopPoleTimetable', {'odpt:busstopPole': pole_id})
    entries = []
    for rec in raw[:120]:
        if not isinstance(rec, dict):
            continue
        calendar = _odpt_bus_text(rec.get('odpt:calendar'))
        title = _odpt_bus_text(rec.get('dc:title'))
        operator = _odpt_bus_operator_name(rec.get('odpt:operator'))
        calendar_label, calendar_kind = _odpt_bus_calendar_label(calendar)
        for row in (rec.get('odpt:busstopPoleTimetableObject') or [])[:350]:
            if not isinstance(row, dict):
                continue
            departure = _odpt_bus_text(row.get('odpt:departureTime'))
            if not re.fullmatch(r'\d{1,2}:\d{2}', departure):
                continue
            entries.append({
                'time': departure,
                'destination': _odpt_bus_text(row.get('odpt:destinationSign')),
                'route': _odpt_bus_text(row.get('odpt:busroutePattern')) or title,
                'calendar': calendar,
                'calendar_label': calendar_label,
                'calendar_kind': calendar_kind,
                'operator': operator,
            })
            if len(entries) >= 600:
                break
        if len(entries) >= 600:
            break
    entries.sort(key=lambda x: (int(x['time'].split(':')[0]), int(x['time'].split(':')[1])))
    return {'state': state, 'items': entries, 'source': 'ODPT',
            'note': '曜日区分ごとの予定時刻です。選択日の運行便を保証するものではありません。'}



@app.get('/api/traffic/bus/odpt/route-pattern')
def get_odpt_bus_route_pattern(pattern_id: str = Query(..., max_length=220)):
    """Return an ordered ODPT stop list, with names resolved via one filtered stop lookup.

    The route pattern provides the ordered stop IDs; this endpoint never infers
    road geometry or substitutes OSM stop coordinates for missing ODPT values.
    """
    if not re.fullmatch(r'odpt\.BusroutePattern:[A-Za-z0-9_.:-]+', pattern_id):
        raise HTTPException(400, '系統IDが不正です')
    state, patterns = _odpt_bus_fetch('BusroutePattern', {'owl:sameAs': pattern_id})
    if state != 'ready':
        return {'state': state, 'items': [], 'source': 'ODPT'}
    pattern = next((r for r in patterns if isinstance(r, dict) and
                    r.get('owl:sameAs') == pattern_id), None)
    if pattern is None:
        return {'state': 'not_found', 'items': [], 'source': 'ODPT',
                'note': 'この系統の停車順序は公開されていません。'}
    ordered = pattern.get('odpt:busstopPoleOrder') or []
    ordered = [r for r in ordered if isinstance(r, dict) and
               isinstance(r.get('odpt:busstopPole'), str)]
    ordered.sort(key=lambda r: int(r.get('odpt:index') or 0))
    ordered = ordered[:180]

    # ODPT BusstopPole supports the odpt:busroutePattern filter. One request
    # resolves all named stops instead of N per-stop requests.
    stop_state, poles = _odpt_bus_fetch('BusstopPole', {'odpt:busroutePattern': pattern_id})
    pole_lookup = {}
    if stop_state == 'ready':
        for pole in poles:
            if isinstance(pole, dict) and isinstance(pole.get('owl:sameAs'), str):
                pole_lookup[pole['owl:sameAs']] = pole
    items = []
    for position, order in enumerate(ordered, 1):
        pole_id = order['odpt:busstopPole']
        pole = pole_lookup.get(pole_id, {})
        latitude, longitude = pole.get('geo:lat'), pole.get('geo:long')
        items.append({
            'index': int(order.get('odpt:index') or position),
            'id': pole_id,
            'name': _odpt_bus_text(pole.get('dc:title')) or '名称未取得',
            'pole_number': _odpt_bus_text(pole.get('odpt:busstopPoleNumber')),
            'lat': latitude if isinstance(latitude, (float, int)) and -90 <= latitude <= 90 else None,
            'lon': longitude if isinstance(longitude, (float, int)) and -180 <= longitude <= 180 else None,
        })
    return {
        'state': 'ready', 'source': 'ODPT', 'pattern_id': pattern_id,
        'title': _odpt_bus_text(pattern.get('dc:title')),
        'operator': _odpt_bus_operator_name(pattern.get('odpt:operator')),
        'stops_state': stop_state,
        'items': items,
        'note': ('ODPTが公開する系統の停留所通過順です。道路の走行経路や実際の運行状況を示すものではありません。'
                 if stop_state == 'ready' else
                 '停留所名称の取得に失敗しました。順序とIDのみ表示しています。'),
    }


# TRAFFIC / BUS: Key-free, read-only OpenStreetMap stop and route discovery.
# This is static, user-maintained map data, NOT live service status or a timetable.
# Public Overpass is a shared resource: queries are small, cached, and globally limited.
import math as _bus_math

_BUS_RADIUS_METERS = 2200
_BUS_TTL_SECONDS = 12 * 3600
_BUS_MAX_DAILY_UPSTREAM_CALLS = 70
_BUS_MIN_INTERVAL_SECONDS = 6
# Independent public Overpass providers; use an Asia-specific fallback for bus stops.
# Keep the request count low: primary returns routes too; fallback prioritizes stops.
_BUS_PROVIDERS = (
    ('global', 'https://overpass.private.coffee/api/interpreter', False),
    ('asia', 'https://ovp.dresel.systems/api-as/interpreter', True),
)
_BUS_PROVIDER_COOLDOWN_SECONDS = 90
_bus_cache_lock = threading.Lock()
_bus_area_cache = {}
_bus_provider_cooldowns = {}
_bus_upstream_usage = {'day': None, 'count': 0, 'last': 0.0}


def _bus_tag(tags, *keys, max_len=110):
    for key in keys:
        val = tags.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()[:max_len]
    return ''


def _bus_distance_m(lat, lon, center_lat, center_lon):
    return _bus_math.hypot((lat - center_lat) * 111_200,
                           (lon - center_lon) * 111_200 * _bus_math.cos(_bus_math.radians(center_lat)))


def _bus_parse_overpass(data, center_lat, center_lon, radius_m=_BUS_RADIUS_METERS):
    if not isinstance(data, dict) or not isinstance(data.get('elements'), list):
        raise ValueError('Unexpected Overpass payload')
    # Overpass may return HTTP 200 but include a query timeout in `remark`.
    # Do not silently interpret that as a real "zero bus stops" response.
    if data.get('remark') and not data['elements']:
        raise ValueError('Overpass query was interrupted')
    elements = data['elements']
    stops, routes, seen_stops, seen_routes = [], [], set(), set()
    for element in elements[:1300]:
        if not isinstance(element, dict):
            continue
        tags = element.get('tags') or {}
        if not isinstance(tags, dict):
            continue
        osm_type = element.get('type')
        osm_id = element.get('id')
        if osm_type not in {'node', 'way', 'relation'} or not isinstance(osm_id, int):
            continue
        identity = f'{osm_type}/{osm_id}'
        if osm_type == 'relation' and tags.get('route') == 'bus':
            if identity in seen_routes:
                continue
            seen_routes.add(identity)
            name = _bus_tag(tags, 'name:ja', 'name', 'ref') or '名称未登録の路線'
            routes.append({
                'id': identity, 'name': name,
                'ref': _bus_tag(tags, 'ref', max_len=55),
                'operator': _bus_tag(tags, 'operator:ja', 'operator', 'network'),
                'from': _bus_tag(tags, 'from'), 'to': _bus_tag(tags, 'to'),
            })
            continue
        if not (tags.get('highway') == 'bus_stop' or
                (tags.get('public_transport') == 'platform' and tags.get('bus') == 'yes')):
            continue
        if identity in seen_stops:
            continue
        point = element if osm_type == 'node' else element.get('center') or {}
        try:
            lat, lon = float(point.get('lat')), float(point.get('lon'))
        except (ValueError, TypeError, AttributeError):
            continue
        if not (_bus_math.isfinite(lat) and _bus_math.isfinite(lon) and
                -90 <= lat <= 90 and -180 <= lon <= 180):
            continue
        dist = _bus_distance_m(lat, lon, center_lat, center_lon)
        if dist > radius_m + 100:
            continue
        seen_stops.add(identity)
        stops.append({
            'id': identity,
            'name': _bus_tag(tags, 'name:ja', 'name', 'ref') or '名称未登録のバス停',
            'operator': _bus_tag(tags, 'operator:ja', 'operator', 'network'),
            'route_ref': _bus_tag(tags, 'route_ref', 'ref', max_len=100),
            'wheelchair': _bus_tag(tags, 'wheelchair', max_len=12),
            'platform_ref': _bus_tag(tags, 'local_ref', 'platform_ref', max_len=30),
            'shelter': _bus_tag(tags, 'shelter', max_len=12),
            'lat': round(lat, 7), 'lon': round(lon, 7), 'distance_m': round(dist),
        })
    stop_limit = 210 if radius_m <= 2200 else 450
    route_limit = 95 if radius_m <= 2200 else 180
    stops.sort(key=lambda s: (s['distance_m'], s['name']))
    routes.sort(key=lambda r: (r['ref'] or r['name'], r['name']))
    return {'stops': stops[:stop_limit], 'routes': routes[:route_limit],
            'partial': bool(data.get('remark')) or len(stops) > stop_limit or len(routes) > route_limit or len(elements) >= 1300}


def _bus_payload(state, record=None, note=''):
    record = record or {}
    return {
        'state': state, 'stops': record.get('stops', []),
        'routes': record.get('routes', []),
        'partial': bool(record.get('partial', False)),
        'center': record.get('center'),
        'radius_m': record.get('radius_m', _BUS_RADIUS_METERS),
        'updated_at': record.get('updated_at'),
        'note': note,
        'source': 'OpenStreetMap / Overpass API',
    }


@app.get('/api/traffic/bus/nearby')
def get_traffic_bus_nearby(latitude: float = Query(..., ge=24, le=46),
                           longitude: float = Query(..., ge=122, le=154),
                           radius_m: int = Query(2200, ge=1000, le=8000)):
    # Scope to Japan and small bounded areas. No API keys or personal data are stored.
    # A small zoomed-in circle must not drift ~0.5 km from the map center.
    # Round to ~100m for <=2.2km, and coarser ~1km for wider searches.
    precision = 3 if radius_m <= 2200 else 2
    qlat, qlon = round(latitude, precision), round(longitude, precision)
    coord_format = f'.{precision}f'
    key = (qlat, qlon, radius_m)
    now = time.monotonic()
    with _bus_cache_lock:
        cached = _bus_area_cache.get(key)
        if cached and now - cached['when'] < _BUS_TTL_SECONDS:
            return _bus_payload('ready', cached, 'キャッシュ済みの地図データ')
        today = datetime.now(timezone.utc).date().isoformat()
        if _bus_upstream_usage['day'] != today:
            _bus_upstream_usage.update(day=today, count=0)
        if (_bus_upstream_usage['count'] >= _BUS_MAX_DAILY_UPSTREAM_CALLS or
                now - _bus_upstream_usage['last'] < _BUS_MIN_INTERVAL_SECONDS):
            return (_bus_payload('stale', cached, '更新制限中。保存済みの情報を表示しています。')
                    if cached else _bus_payload('limited', note='更新間隔の制限中です。少し時間を置いて再検索してください。'))

        # Query the detailed stop/route data once. If the primary service fails,
        # use a less expensive stops-only query on a separate regional provider.
        stop_query = (f'[out:json][timeout:16];('
                      f'node(around:{radius_m},{qlat:{coord_format}},{qlon:{coord_format}})["highway"="bus_stop"];'
                      f'node(around:{radius_m},{qlat:{coord_format}},{qlon:{coord_format}})["public_transport"="platform"]["bus"="yes"];'
                      f'way(around:{radius_m},{qlat:{coord_format}},{qlon:{coord_format}})["public_transport"="platform"]["bus"="yes"];'
                      f');out center 1300;')
        route_query = (f'[out:json][timeout:16];('
                       f'node(around:{radius_m},{qlat:{coord_format}},{qlon:{coord_format}})["highway"="bus_stop"];'
                       f'node(around:{radius_m},{qlat:{coord_format}},{qlon:{coord_format}})["public_transport"="platform"]["bus"="yes"];'
                       f'way(around:{radius_m},{qlat:{coord_format}},{qlon:{coord_format}})["public_transport"="platform"]["bus"="yes"];'
                       f'relation(around:{radius_m},{qlat:{coord_format}},{qlon:{coord_format}})["route"="bus"];'
                       f');out center 1300;')
        last_problem = ''
        did_query = False
        for provider, endpoint, stops_only in _BUS_PROVIDERS:
            if _bus_upstream_usage['count'] >= _BUS_MAX_DAILY_UPSTREAM_CALLS:
                break
            if now < _bus_provider_cooldowns.get(provider, 0):
                continue
            _bus_upstream_usage['count'] += 1
            if not did_query:
                _bus_upstream_usage['last'] = now
            did_query = True
            query = stop_query if stops_only else route_query
            req = _traffic_urlreq.Request(
                endpoint,
                data=_traffic_urlparse.urlencode({'data': query}).encode('utf-8'),
                headers={'Accept': 'application/json',
                         'Content-Type': 'application/x-www-form-urlencoded',
                         'User-Agent': 'WITHLOG-Bus-Explorer/1.1 (small-area OSM bus-stop viewer)'},
                method='POST',
            )
            try:
                with _traffic_urlreq.urlopen(req, timeout=18) as resp:
                    raw = resp.read(2_000_001)
                if len(raw) > 2_000_000:
                    raise ValueError('Overpass payload too large')
                parsed = _bus_parse_overpass(json.loads(raw), qlat, qlon, radius_m)
                if stops_only:
                    parsed['routes'] = []
                    parsed['partial'] = True
                record = {**parsed, 'center': {'lat': qlat, 'lon': qlon},
                          'updated_at': datetime.now(timezone.utc).isoformat(),
                          'when': time.monotonic(), 'radius_m': radius_m}
                # One cache entry for each coarse area; no DB changes needed.
                if len(_bus_area_cache) >= 95:
                    oldest = min(_bus_area_cache, key=lambda k: _bus_area_cache[k]['when'])
                    del _bus_area_cache[oldest]
                _bus_area_cache[key] = record
                note = ('バス停を優先して取得しました。路線一覧は今回は取得していません。'
                        if stops_only else 'バス停・路線の地図データを取得しました。')
                return _bus_payload('ready', record, note + (' 広域検索は最大450地点の一部表示です。' if radius_m > 2200 and record.get('partial') else ''))
            except _TrafficHTTPError as error:
                # 429/406: back off, NEVER retry the same provider immediately.
                last_problem = f'HTTP {error.code}'
                _bus_provider_cooldowns[provider] = time.monotonic() + _BUS_PROVIDER_COOLDOWN_SECONDS
                print(f'[TRAFFIC BUS OSM] {provider}: {last_problem}', flush=True)
                if error.code == 400:  # A malformed query must be fixed, not retried.
                    break
            except (_TrafficURLError, ValueError, TimeoutError, OSError, json.JSONDecodeError) as error:
                last_problem = type(error).__name__
                _bus_provider_cooldowns[provider] = time.monotonic() + _BUS_PROVIDER_COOLDOWN_SECONDS
                print(f'[TRAFFIC BUS OSM] {provider}: {last_problem}', flush=True)

        # Return a clear error rather than pretending that no stops exist.
        if not did_query:
            note = '公開データの取得元が一時的に利用できません。約90秒後に再検索してください。'
            return (_bus_payload('stale', cached, note) if cached
                    else _bus_payload('limited', note=note))
        note = ('公開データ取得に失敗しました' + (f'（{last_problem}）' if last_problem else '') +
                '。時間をおいて再検索してください。')
        return (_bus_payload('stale', cached, note) if cached
                else _bus_payload('error', note=note))


# Route discovery runs separately from stop discovery. A stops-only fallback must
# not prevent a user from requesting routes later. Shared rate limit protects OSM.
_BUS_ROUTES_TTL = 12 * 3600
_bus_routes_cache = {}

# Independently verified operator links. These entries are informational and do
# NOT claim OSM geometry, live operation or route-map coverage.
# Independently verified routes for supported regional hubs. The OSM search below
# works in *any* selected/current-location area; these entries are only fallbacks.
# Keep information-only entries separate from actual geometry and live status.
_BUS_AIRPORT_OFFICIAL_HUBS = (
    (35.6812, 139.7671, 9000, (
        ('tokyo-haneda', '羽田空港連絡バス（東京駅八重洲北口）', '京浜急行バス・東京空港交通', '東京駅八重洲北口（鉄鋼ビル）', '羽田空港', 'https://www.keikyu-bus.co.jp/airport/h-tokyo/'),
        ('tokyo-narita', 'エアポートバス東京・成田', 'AIRPORT BUS TYO-NRT', '東京駅', '成田空港', 'https://tyo-nrt.com/'),
    )),
    (35.6586, 139.3390, 10000, (
        ('hachioji-haneda', '高尾・八王子～羽田空港線', '西東京バス・東京空港交通', '高尾・八王子', '羽田空港', 'https://www.nisitokyobus.co.jp/kousoku/298.html'),
    )),
    (43.0687, 141.3508, 14000, (
        ('sapporo-chitose', '札幌都心～新千歳空港', '北都交通・北海道中央バス', '札幌都心', '新千歳空港', 'https://www.hokto.co.jp/sapporo-chitose/'),
        ('sapporo-okadama', '札幌都心～丘珠空港', '北都交通', '札幌市内', '丘珠空港', 'https://www.hokto.co.jp/airport-liner-bus/'),
    )),
    (42.7752, 141.6923, 7500, (
        ('chitose-sapporo', '新千歳空港～札幌都心', '北都交通・北海道中央バス', '新千歳空港', '札幌都心', 'https://www.hokto.co.jp/sapporo-chitose/'),
    )),
    (34.7025, 135.4959, 12000, (
        ('osaka-itami', '大阪駅前～大阪（伊丹）空港', '阪急観光バス', '大阪駅前（梅田）', '大阪（伊丹）空港', 'https://www.hankyu-kankobus.co.jp/limousine/'),
        ('osaka-kansai', '大阪駅前～関西国際空港', '関西空港交通ほか', '大阪駅前（梅田）', '関西国際空港', 'https://www.kate.co.jp/timetable/detail/UM/'),
    )),
    (33.5902, 130.4206, 9000, (
        ('hakata-fukuoka', '博多駅筑紫口～福岡空港国際線', '西日本鉄道', '博多駅筑紫口', '福岡空港国際線', 'https://www.nishitetsu.jp/bus/rosen/sightseeing/'),
    )),
)


def _bus_official_airport_routes(lat, lon):
    result = []
    for hub_lat, hub_lon, radius, entries in _BUS_AIRPORT_OFFICIAL_HUBS:
        if _bus_distance_m(lat, lon, hub_lat, hub_lon) > radius:
            continue
        for code, name, operator, origin, destination, url in entries:
            result.append({
                'id': f'official/{code}', 'name': name, 'ref': '空港連絡',
                'operator': operator, 'from': origin, 'to': destination,
                'official_url': url, 'official_only': True, 'category': 'airport',
            })
    return result


def _bus_merge_official_routes(routes, lat, lon):
    official = _bus_official_airport_routes(lat, lon)
    if not official:
        return list(routes)
    return official + list(routes)


# Official operator directory entries are reference links, not GTFS feeds or proof
# of operation on a given day. Keep them separate from OSM route geometry.
_BUS_INTERCITY_OFFICIAL_HUBS = (
    (43.0687, 141.3508, 19000, '札幌駅周辺', (
        ('高速いわない号', '岩内', 'https://www.chuo-bus.co.jp/highway/index.cgi?n=27&o=1&ope=det&t=21'),
        ('高速おたる号', '小樽', 'https://www.chuo-bus.co.jp/highway/'),
        ('高速よいち号', '余市', 'https://www.chuo-bus.co.jp/highway/'),
        ('高速ニセコ号', 'ニセコ', 'https://www.chuo-bus.co.jp/highway/'),
        ('高速あさひかわ号', '旭川', 'https://www.chuo-bus.co.jp/highway/'),
        ('高速ふらの号', '富良野', 'https://www.chuo-bus.co.jp/highway/'),
        ('高速なよろ号', '名寄', 'https://www.chuo-bus.co.jp/highway/'),
        ('高速たきかわ号', '滝川', 'https://www.chuo-bus.co.jp/highway/'),
        ('高速いわみざわ号', '岩見沢', 'https://www.chuo-bus.co.jp/highway/'),
        ('高速みかさ号', '三笠', 'https://www.chuo-bus.co.jp/highway/'),
        ('高速くりやま号', '栗山', 'https://www.chuo-bus.co.jp/highway/'),
        ('高速とまこまい号', '苫小牧', 'https://www.chuo-bus.co.jp/highway/'),
        ('高速るもい号', '留萌', 'https://www.chuo-bus.co.jp/highway/'),
        ('高速はこだて号', '函館', 'https://www.chuo-bus.co.jp/highway/'),
        ('スターライト釧路号', '釧路', 'https://www.chuo-bus.co.jp/highway/'),
        ('ポテトライナー', '帯広', 'https://www.chuo-bus.co.jp/highway/'),
        ('ドリーミントオホーツク号', '北見・網走', 'https://www.chuo-bus.co.jp/highway/'),
        ('流氷もんべつ号', '紋別', 'https://www.chuo-bus.co.jp/highway/'),
        ('高速えんがる号', '遠軽', 'https://www.chuo-bus.co.jp/highway/'),
    )),
)


def _bus_official_intercity_routes(lat, lon):
    results = []
    for hub_lat, hub_lon, radius, origin, entries in _BUS_INTERCITY_OFFICIAL_HUBS:
        if _bus_distance_m(lat, lon, hub_lat, hub_lon) > radius:
            continue
        for idx, (name, destination, url) in enumerate(entries):
            results.append({
                'id': f'official/intercity-sapporo-{idx}', 'name': name,
                'ref': '高速・都市間', 'operator': '北海道中央バスほか',
                'from': origin, 'to': destination, 'official_url': url,
                'official_only': True, 'category': 'intercity',
                'official_note': '事業者の公式路線案内に掲載された路線です。現在の運行・停留所・時刻は公式サイトで確認してください。',
            })
    return results


def _bus_is_intercity_route(route):
    if route.get('category') == 'intercity':
        return True
    import re as _re
    # "急行" alone is often a regular city bus, not a highway service.
    wording = ' '.join(str(route.get(key) or '') for key in ('name', 'ref', 'from', 'to'))
    return bool(_re.search(r'高速|都市間|長距離|高速バス|highway|intercity|\bcoach\b|\bexpressway\b|特急(?:バス|\S*号)', wording, _re.I))


def _bus_merge_intercity_routes(osm_routes, lat, lon):
    official = _bus_official_intercity_routes(lat, lon)
    osm = [route for route in osm_routes if _bus_is_intercity_route(route)]
    # Prefer an OSM relation with drawable geometry for a route named the same
    # as a curated official entry; otherwise keep the official link.
    def normalized(name):
        return re.sub(r'[\s\u3000・()（）]+', '', str(name or '')).lower()
    osm_names = {normalized(route.get('name')) for route in osm}
    return [route for route in official if normalized(route['name']) not in osm_names] + osm


def _bus_parse_route_list(data):
    if not isinstance(data, dict) or not isinstance(data.get('elements'), list):
        raise ValueError('Unexpected Overpass route payload')
    if data.get('remark'):
        raise ValueError('Overpass reported an interrupted route query')
    routes, seen = [], set()
    for element in data['elements'][:800]:
        if not isinstance(element, dict) or element.get('type') != 'relation':
            continue
        tags = element.get('tags') or {}
        osm_id = element.get('id')
        if not isinstance(tags, dict) or not isinstance(osm_id, int) or tags.get('route') not in {'bus', 'coach'}:
            continue
        if osm_id in seen:
            continue
        seen.add(osm_id)
        routes.append({
            'id': f'relation/{osm_id}',
            'name': _bus_tag(tags, 'name:ja', 'name', 'ref') or '名称未登録の路線',
            'ref': _bus_tag(tags, 'ref', max_len=55),
            'operator': _bus_tag(tags, 'operator:ja', 'operator', 'network'),
            'from': _bus_tag(tags, 'from'), 'to': _bus_tag(tags, 'to'),
            'category': 'intercity' if tags.get('route') == 'coach' else 'local',
        })
    routes.sort(key=lambda r: (r['ref'] or r['name'], r['name']))
    return {'routes': routes[:250], 'partial': len(routes) > 250 or len(data['elements']) >= 800}


@app.get('/api/traffic/bus/routes')
def get_traffic_bus_routes(latitude: float = Query(..., ge=24, le=46),
                           longitude: float = Query(..., ge=122, le=154),
                           category: str = Query('all', pattern='^(all|airport|intercity)$'),
                           radius_m: int = Query(2200, ge=1000, le=8000)):
    qlat, qlon = round(latitude, 2), round(longitude, 2)
    key = (qlat, qlon, category, radius_m)
    now = time.monotonic()
    with _bus_cache_lock:
        cached = _bus_routes_cache.get(key)
        if cached and now - cached['when'] < _BUS_ROUTES_TTL:
            return {'state': 'ready', **cached['data'], 'cached': True}
        today = datetime.now(timezone.utc).date().isoformat()
        if _bus_upstream_usage['day'] != today:
            _bus_upstream_usage.update(day=today, count=0)
        if (_bus_upstream_usage['count'] >= _BUS_MAX_DAILY_UPSTREAM_CALLS or
                now - _bus_upstream_usage['last'] < _BUS_MIN_INTERVAL_SECONDS):
            official = (_bus_official_intercity_routes(qlat, qlon) if category == 'intercity' else _bus_official_airport_routes(qlat, qlon))
            if official:
                return {'state': 'ready', 'routes': official, 'partial': True,
                        'note': 'APIの再取得制限中です。確認済み公式案内を表示しています（地図線なし）。'}
            return {'state': 'limited', 'routes': [], 'note':
                    '公開APIへのアクセス間隔を制限しています。少し時間をおいて再試行してください。'}
        if category == 'airport':
            # Target airport-related names and endpoints around the search center,
            # without downloading complete long-distance route geometry.
            # Search in any city: airports may appear only in from/to/via or
            # service descriptions rather than in the route name. Avoid pulling
            # full geometry; filter tags at the Overpass server.
            airport_words = '空港|羽田|成田|新千歳|伊丹空港|関西国際|関空|福岡空港|airport|limousine|airbus|エアポート'
            query = (f'[out:json][timeout:22];relation(around:{max(8500, radius_m)},'
                     f'{qlat:.2f},{qlon:.2f})["route"="bus"]'
                     f'[~"^(name|from|to|via|description|network)$"~"{airport_words}",i];'
                     'out tags 260;')
        elif category == 'intercity':
            # Express/coach services often terminate far outside the stop-search
            # radius. Fetch only matching *tags*, never all long-distance geometry.
            # OSM coverage is incomplete; a zero-result response is not proof
            # that no scheduled bus services operate in the region.
            words = '高速|都市間|長距離|高速バス|highway|intercity|coach|expressway|特急.*号'
            query = (f'[out:json][timeout:24];('
                     f'relation(around:{max(12000, radius_m)},{qlat:.2f},{qlon:.2f})["route"="coach"];'
                     f'relation(around:{max(12000, radius_m)},{qlat:.2f},{qlon:.2f})["route"="bus"]'
                     f'[~"^(name|name:ja|ref|network|description|operator)$"~"{words}",i];'
                     ');out tags 650;')
        else:
            # Route discovery extends beyond the 2.2 km stop map: the latter
            # stays fast while regional/local services are easier to discover.
            query = (f'[out:json][timeout:24];('
                     f'relation(around:{max(5500, radius_m)},{qlat:.2f},{qlon:.2f})["route"="bus"];'
                     f'relation(around:{max(5500, radius_m)},{qlat:.2f},{qlon:.2f})["route"="coach"];'
                     ');out tags 800;')
        last_problem = ''
        attempted = False
        for name, endpoint, _ in _BUS_PROVIDERS:
            if _bus_upstream_usage['count'] >= _BUS_MAX_DAILY_UPSTREAM_CALLS:
                break
            if time.monotonic() < _bus_provider_cooldowns.get(name, 0):
                continue
            attempted = True
            _bus_upstream_usage['count'] += 1
            _bus_upstream_usage['last'] = time.monotonic()
            req = _traffic_urlreq.Request(
                endpoint,
                data=_traffic_urlparse.urlencode({'data': query}).encode('utf-8'),
                headers={'Accept': 'application/json',
                         'Content-Type': 'application/x-www-form-urlencoded',
                         'User-Agent': 'WITHLOG-Bus-Explorer/1.3 (on-demand route list)'},
                method='POST')
            try:
                with _traffic_urlreq.urlopen(req, timeout=25) as response:
                    raw = response.read(1_000_001)
                if len(raw) > 1_000_000:
                    raise ValueError('Route list too large')
                parsed = _bus_parse_route_list(json.loads(raw))
                data = {**parsed,
                        'routes': (_bus_merge_intercity_routes(parsed['routes'], qlat, qlon)
                                   if category == 'intercity' else _bus_merge_official_routes(parsed['routes'], qlat, qlon)),
                        'updated_at': datetime.now(timezone.utc).isoformat(),
                        'note': 'OSM登録路線と公式事業者の路線案内を表示。公式案内は時刻表・現在の運行保証ではありません。'}
                if len(_bus_routes_cache) >= 95:
                    oldest = min(_bus_routes_cache, key=lambda k: _bus_routes_cache[k]['when'])
                    del _bus_routes_cache[oldest]
                _bus_routes_cache[key] = {'when': time.monotonic(), 'data': data}
                return {'state': 'ready', **data, 'cached': False}
            except _TrafficHTTPError as error:
                last_problem = f'HTTP {error.code}'
                _bus_provider_cooldowns[name] = time.monotonic() + _BUS_PROVIDER_COOLDOWN_SECONDS
                print(f'[TRAFFIC BUS ROUTES] {name}: {last_problem}', flush=True)
                if error.code == 400:
                    break
            except (_TrafficURLError, ValueError, TimeoutError, OSError, json.JSONDecodeError) as error:
                last_problem = type(error).__name__
                _bus_provider_cooldowns[name] = time.monotonic() + _BUS_PROVIDER_COOLDOWN_SECONDS
                print(f'[TRAFFIC BUS ROUTES] {name}: {last_problem}', flush=True)
        official = (_bus_official_intercity_routes(qlat, qlon) if category == 'intercity' else _bus_official_airport_routes(qlat, qlon))
        if official:
            return {'state': 'ready', 'routes': official, 'partial': True,
                    'note': 'OSM路線の取得に失敗したため、確認できる公式案内のみ表示しています。路線の地図線はありません。'}
        if not attempted:
            return {'state': 'limited', 'routes': [],
                    'note': 'データ提供元の再試行待機中です。約90秒後に再度お試しください。'}
        return {'state': 'error', 'routes': [],
                'note': f'路線の取得に失敗しました（{last_problem}）。時間をおいて再試行してください。'}


# TRAFFIC / BUS STEP 3: fetch only the selected OSM bus route geometry.
# Never connect disjoint ways into a fabricated straight line.
_BUS_ROUTE_TTL = 12 * 3600
_BUS_ROUTE_DAILY_LIMIT = 55
_BUS_ROUTE_MIN_INTERVAL = 5
_bus_route_cache = {}
_bus_route_usage = {'day': None, 'count': 0, 'last': 0.0}


def _bus_route_geometry(payload, relation_id):
    """Read Overpass 'relation(id);out geom;' without inventing road connections."""
    elements = payload.get('elements') if isinstance(payload, dict) else None
    if not isinstance(elements, list):
        raise ValueError('Invalid Overpass relation response')
    relation = next((e for e in elements if isinstance(e, dict) and
                     e.get('type') == 'relation' and e.get('id') == relation_id), None)
    if not relation:
        return {'segments': [], 'stops': [], 'partial': False,
                'reason': '路線の登録情報が見つかりませんでした。'}
    nodes = {e.get('id'): e for e in elements if isinstance(e, dict) and e.get('type') == 'node'}
    ways = {e.get('id'): e for e in elements if isinstance(e, dict) and e.get('type') == 'way'}
    segments, stops, count = [], [], 0
    for member in relation.get('members', []):
        if not isinstance(member, dict):
            continue
        kind = member.get('type')
        role = str(member.get('role', '')).lower()
        if kind == 'way' and role not in ('platform', 'stop', 'platform_entry_only', 'platform_exit_only'):
            geometry = member.get('geometry') or ways.get(member.get('ref'), {}).get('geometry') or []
            points = []
            for point in geometry:
                try:
                    lat, lon = float(point['lat']), float(point['lon'])
                except (TypeError, ValueError, KeyError):
                    continue
                if _bus_math.isfinite(lat) and _bus_math.isfinite(lon) and 24 <= lat <= 46 and 122 <= lon <= 154:
                    points.append([round(lat, 6), round(lon, 6)])
            if len(points) >= 2:
                segments.append(points)
                count += len(points)
        elif kind == 'node' and ('stop' in role or 'platform' in role):
            point = member if 'lat' in member else nodes.get(member.get('ref'), {})
            try:
                lat, lon = float(point['lat']), float(point['lon'])
            except (TypeError, ValueError, KeyError):
                continue
            if 24 <= lat <= 46 and 122 <= lon <= 154:
                tags = point.get('tags') or nodes.get(member.get('ref'), {}).get('tags') or {}
                if not stops or (stops[-1]['lat'], stops[-1]['lon']) != (round(lat, 6), round(lon, 6)):
                    stops.append({'lat': round(lat, 6), 'lon': round(lon, 6),
                                  'name': str(tags.get('name', ''))[:100]})
        if len(segments) >= 350 or count >= 12000:
            break
    return {'segments': segments, 'stops': stops[:250],
            'partial': len(segments) >= 350 or count >= 12000,
            'reason': '' if segments else 'この路線には描画できる道路形状が登録されていません。'}


@app.get('/api/traffic/bus/route/{relation_id}')
def get_traffic_bus_route(relation_id: int):
    if not 1 <= relation_id <= 10_000_000_000_000:
        raise HTTPException(status_code=422, detail='路線IDが正しくありません。')
    now = time.monotonic()
    with _bus_cache_lock:
        cached = _bus_route_cache.get(relation_id)
        if cached and now - cached['when'] < _BUS_ROUTE_TTL:
            return {**cached['data'], 'state': 'ready', 'cached': True}
        today = datetime.now(timezone.utc).date().isoformat()
        if _bus_route_usage['day'] != today:
            _bus_route_usage.update(day=today, count=0)
        if (_bus_route_usage['count'] >= _BUS_ROUTE_DAILY_LIMIT or
                now - _bus_route_usage['last'] < _BUS_ROUTE_MIN_INTERVAL):
            return {'state': 'limited', 'segments': [],
                    'note': '公開APIへのアクセスを制限しています。少し時間を置いて再度お試しください。'}
        _bus_route_usage['last'] = now
        _bus_route_usage['count'] += 1
        # Request only the selected relation. out geom includes member-way geometries.
        query = f'[out:json][timeout:25];relation({relation_id});out geom;'
        last_problem = ''
        for provider, endpoint, _ in _BUS_PROVIDERS:
            if time.monotonic() < _bus_provider_cooldowns.get(provider, 0):
                continue
            req = _traffic_urlreq.Request(
                endpoint,
                data=_traffic_urlparse.urlencode({'data': query}).encode('utf-8'),
                headers={'Accept': 'application/json',
                         'Content-Type': 'application/x-www-form-urlencoded',
                         'User-Agent': 'WITHLOG-Bus-Explorer/1.5 (on-demand route geometry)'},
                method='POST')
            try:
                with _traffic_urlreq.urlopen(req, timeout=29) as response:
                    raw = response.read(8_000_001)
                if len(raw) > 8_000_000:
                    raise ValueError('Route geometry too large')
                parsed = _bus_route_geometry(json.loads(raw), relation_id)
                record = {**parsed, 'note': parsed.pop('reason', ''),
                          'source': 'OpenStreetMap / Overpass API',
                          'updated_at': datetime.now(timezone.utc).isoformat()}
                if len(_bus_route_cache) >= 120:
                    oldest = min(_bus_route_cache, key=lambda k: _bus_route_cache[k]['when'])
                    del _bus_route_cache[oldest]
                _bus_route_cache[relation_id] = {'data': record, 'when': time.monotonic()}
                return {**record, 'state': 'ready', 'cached': False}
            except (_TrafficHTTPError, _TrafficURLError, ValueError, TimeoutError,
                    OSError, json.JSONDecodeError) as exc:
                last_problem = f'HTTP {exc.code}' if isinstance(exc, _TrafficHTTPError) else type(exc).__name__
                _bus_provider_cooldowns[provider] = time.monotonic() + _BUS_PROVIDER_COOLDOWN_SECONDS
                print(f'[TRAFFIC BUS ROUTE] {provider}: {last_problem}: {exc}', flush=True)
        return {'state': 'error', 'segments': [],
                'note': f'路線形状を取得できませんでした（{last_problem or "提供元が利用できません"}）。再度お試しください。'}

# --- GTFS Schedule (ODPT-independent, licensed public feeds) ---
# Remote GTFS is fetched only for a nearby supported area; it is cached for 24h.
# The providers are explicitly allowlisted and require no ODPT login.
import csv as _gtfs_csv
import io as _gtfs_io
import math as _gtfs_math
import zipfile as _gtfs_zipfile
import urllib.request as _gtfs_urlrequest
from zoneinfo import ZoneInfo as _GTFSZoneInfo

_GTFS_CACHE = {}
_GTFS_LOCK = threading.Lock()
_GTFS_MAX_UNCOMPRESSED = 140 * 1024 * 1024
_GTFS_MAX_ARCHIVE_BYTES = 42 * 1024 * 1024
_GTFS_REFRESH_SECONDS = 86400
_GTFS_REMOTE_SOURCES = (
    {
        'id': 'nemurokotsu', 'name': '根室交通', 'region': '北海道・根室',
        'latitude': 43.329, 'longitude': 145.583, 'radius_km': 65,
        'url': 'https://api.gtfs-data.jp/v2/organizations/nemurokotsu/feeds/nemurobus/files/feed.zip?rid=current',
        'credit_url': 'https://gtfs-data.jp/search?pref=%E5%8C%97%E6%B5%B7%E9%81%93&target_feed=nemurokotsu%2Anemurobus',
        'license': 'CC0 1.0',
    },
    {
        'id': 'takeyakotsu', 'name': 'タケヤ交通', 'region': '宮城県・仙台周辺',
        'latitude': 38.26, 'longitude': 140.88, 'radius_km': 85,
        'url': 'https://api.gtfs-data.jp/v2/organizations/takeyakoutu/feeds/takeyakotsu/files/feed.zip?rid=current',
        'credit_url': 'https://gtfs-data.jp/search?target_feed=takeyakoutu%2Atakeyakotsu',
        'license': 'CC BY 4.0',
    },
    {
        'id': 'kobecity', 'name': '神戸市コミュニティバス', 'region': '兵庫県・神戸周辺',
        'latitude': 34.69, 'longitude': 135.19, 'radius_km': 38,
        'url': 'https://api.gtfs-data.jp/v2/organizations/kobecity/feeds/kobe-shiokaze/files/feed.zip?rid=current',
        'credit_url': 'https://gtfs-data.jp/search?agencyName=%E7%A5%9E%E6%88%B8&pref=%E5%85%B5%E5%BA%AB%E7%9C%8C&target_feed=kobecity%2Akobe-shiokaze',
        'license': 'CC BY 2.1 JP',
    },
    {
        'id': 'shiokazeline', 'name': 'しおかぜライン', 'region': '北海道・岩内／共和周辺',
        'latitude': 42.974, 'longitude': 140.51, 'radius_km': 42,
        'url': 'https://api.gtfs-data.jp/v2/organizations/gan-wu/feeds/shiokazeline/files/feed.zip?rid=current',
        'credit_url': 'https://www.transit.land/data/feeds/f-gan~wu~shiokazeline',
        'license': 'CC BY 4.0',
    },
    # Additional independently published GTFS Schedule feeds (ODPT key not required).
    # Only published feed links with identified operator/licence are included.
    {
        'id': 'chitetsubus', 'name': '富山地方鉄道バス', 'region': '富山県・富山市周辺',
        'latitude': 36.6953, 'longitude': 137.2113, 'radius_km': 75,
        'url': 'https://api.gtfs-data.jp/v2/organizations/chitetsu/feeds/chitetsubus/files/feed.zip?rid=current',
        'credit_url': 'https://gtfs-data.jp/search?pref=%E5%AF%8C%E5%B1%B1%E7%9C%8C&target_feed=chitetsu%2Achitetsubus',
        'license': 'CC0 1.0',
    },
    {
        'id': 'uedabus', 'name': '上田バス', 'region': '長野県・上田周辺',
        'latitude': 36.4019, 'longitude': 138.2491, 'radius_km': 45,
        'url': 'https://api.gtfs-data.jp/v2/organizations/uedabus/feeds/noriai_bus/files/feed.zip?rid=current',
        'credit_url': 'https://gtfs-data.jp/search?target_feed=uedabus%2Anoriai_bus',
        'license': 'CC BY 4.0',
    },
    {
        'id': 'yaobus', 'name': 'YAOバス', 'region': '岐阜県・八百津周辺',
        'latitude': 35.475, 'longitude': 137.142, 'radius_km': 35,
        'url': 'https://api.gtfs-data.jp/v2/organizations/yaotsutown/feeds/yaobus/files/feed.zip?rid=current',
        'credit_url': 'https://gtfs-data.jp/search?target_feed=yaotsutown%2Ayaobus',
        'license': 'CC BY 4.0',
    },
    {
        'id': 'kasugacity', 'name': '春日市コミュニティバスやよい', 'region': '福岡県・春日市周辺',
        'latitude': 33.535, 'longitude': 130.471, 'radius_km': 27,
        'url': 'https://api.gtfs-data.jp/v2/organizations/kasugacity/feeds/yayoi_kasuga/files/feed.zip?rid=current',
        'credit_url': 'https://gtfs-data.jp/search?target_feed=kasugacity%2Ayayoi_kasuga',
        'license': 'CC BY 4.0',
    },
    # Kanto public GTFS: independently licensed, no ODPT account required.
    {
        'id': 'tachikawa-kururin', 'name': '立川市くるりんバス', 'region': '東京都・立川／昭島周辺',
        'latitude': 35.7138, 'longitude': 139.4079, 'radius_km': 18,
        'url': 'https://api.gtfs-data.jp/v2/organizations/tachikawacity/feeds/kururinbus/files/feed.zip?rid=current',
        'credit_url': 'https://gtfs-data.jp/search?target_feed=tachikawacity%2Akururinbus',
        'license': 'CC BY 4.0',
    },
    {
        'id': 'mizuho-community', 'name': '瑞穂町コミュニティバス', 'region': '東京都・瑞穂町／羽村周辺',
        'latitude': 35.7719, 'longitude': 139.3548, 'radius_km': 18,
        'url': 'https://api.gtfs-data.jp/v2/organizations/mizuhotown/feeds/communitybus/files/feed.zip?rid=current',
        'credit_url': 'https://gtfs-data.jp/search?target_feed=mizuhotown%2Acommunitybus',
        'license': 'CC BY 4.0',
    },
    {
        'id': 'katori-junkan', 'name': '香取市循環バス', 'region': '千葉県・香取／佐原周辺',
        'latitude': 35.8978, 'longitude': 140.4994, 'radius_km': 25,
        'url': 'https://api.gtfs-data.jp/v2/organizations/katoricity/feeds/katori-junkan/files/feed.zip?rid=current',
        'credit_url': 'https://gtfs-data.jp/search?target_feed=katoricity%2Akatori-junkan',
        'license': 'CC0 1.0',
    },
)


# 2026-12 expansion: verified official Fujikyu GTFS download links and
# published GTFS Data Repository current-feed URLs. Keep the exact provider
# credit/license in responses; never substitute a timetable for missing data.
# Availability is tested per-source after deploying to Render.
_GTFS_REMOTE_SOURCES += (
    # Yamanashi: Fujikyu's official GTFS-JP plus four local government feeds.
    {
        'id': 'yamanashi-fujikyu', 'name': '富士急バス',
        'region': '山梨県・富士五湖／富士吉田／甲府／大月周辺',
        'latitude': 35.4981, 'longitude': 138.7691, 'radius_km': 60,
        'url': 'https://gtfs-jp.buskita.com/fjb/gtfs.zip',
        'credit_url': 'https://bus.fujikyu.co.jp/rosen/gtfs/',
        'license': '公式オープンデータ（提供元の利用条件を確認）',
    },
    {
        'id': 'yamanashi-kai', 'name': '甲斐市民バス', 'region': '山梨県・甲斐市／竜王周辺',
        'latitude': 35.6671, 'longitude': 138.5160, 'radius_km': 22,
        'url': 'https://api.gtfs-data.jp/v2/organizations/kaicity/feeds/kaicitybus/files/feed.zip?rid=current',
        'credit_url': 'https://gtfs-data.jp/search?target_feed=kaicity%2Akaicitybus',
        'license': 'CC0 1.0',
    },
    {
        'id': 'yamanashi-hokuto', 'name': '北杜市民バス', 'region': '山梨県・北杜市／長坂周辺',
        'latitude': 35.8275, 'longitude': 138.3675, 'radius_km': 48,
        'url': 'https://api.gtfs-data.jp/v2/organizations/yamanashi-hokutocity/feeds/hokuto-bus/files/feed.zip?rid=current',
        'credit_url': 'https://gtfs-data.jp/search?target_feed=yamanashi-hokutocity%2Ahokuto-bus',
        'license': 'CC BY 4.0',
    },
    {
        'id': 'yamanashi-ichikawamisato', 'name': '市川三郷町コミュニティバス',
        'region': '山梨県・市川三郷町周辺', 'latitude': 35.56, 'longitude': 138.51,
        'radius_km': 20,
        'url': 'https://api.gtfs-data.jp/v2/organizations/ichikawamisatotown/feeds/ichikawamisatobus/files/feed.zip?rid=current',
        'credit_url': 'https://gtfs-data.jp/search?target_feed=ichikawamisatotown%2Aichikawamisatobus',
        'license': 'CC BY 4.0',
    },
    {
        'id': 'yamanashi-kosuge', 'name': '小菅村営バス',
        'region': '山梨県・小菅村／大月市北東部周辺',
        'latitude': 35.76, 'longitude': 138.94, 'radius_km': 22,
        'url': 'https://api.gtfs-data.jp/v2/organizations/kosugevillage/feeds/kosugesoneibus/files/feed.zip?rid=current',
        'credit_url': 'https://gtfs-data.jp/search?target_feed=kosugevillage%2Akosugesoneibus',
        'license': 'CC0 1.0',
    },
    # Tokyo
    {
        'id': 'tokyo-fujiexpress', 'name': 'フジエクスプレス（港区ちぃばす）',
        'region': '東京都・港区周辺', 'latitude': 35.656, 'longitude': 139.744,
        'radius_km': 16,
        'url': 'https://gtfs-jp.buskita.com/fxc/gtfs.zip',
        'credit_url': 'https://bus.fujikyu.co.jp/rosen/gtfs/',
        'license': '公式オープンデータ（提供元の利用条件を確認）',
    },
    {
        'id': 'tokyo-akishima', 'name': '昭島市Aバス',
        'region': '東京都・昭島市周辺', 'latitude': 35.708, 'longitude': 139.355,
        'radius_km': 15,
        'url': 'https://api.gtfs-data.jp/v2/organizations/akishimacity/feeds/Abus/files/feed.zip?rid=current',
        'credit_url': 'https://gtfs-data.jp/search?target_feed=akishimacity%2AAbus',
        'license': 'CC0 1.0',
    },
    # Kanagawa
    {
        'id': 'kanagawa-fujikyu-shonan', 'name': '富士急モビリティ湘南',
        'region': '神奈川県・小田原／西湘周辺',
        'latitude': 35.285, 'longitude': 139.15, 'radius_km': 32,
        'url': 'https://gtfs-jp.buskita.com/fmo_shonan/gtfs.zip',
        'credit_url': 'https://bus.fujikyu.co.jp/rosen/gtfs/',
        'license': '公式オープンデータ（提供元の利用条件を確認）',
    },
    {
        'id': 'kanagawa-chigasaki', 'name': '茅ヶ崎市コミュニティバスえぼし号',
        'region': '神奈川県・茅ヶ崎市周辺', 'latitude': 35.33,
        'longitude': 139.405, 'radius_km': 20,
        'url': 'https://api.gtfs-data.jp/v2/organizations/chigasakicity/feeds/eboshigou/files/feed.zip?rid=current',
        'credit_url': 'https://gtfs-data.jp/search?target_feed=chigasakicity%2Aeboshigou',
        'license': 'CC BY 4.0',
    },
    # Saitama
    {
        'id': 'saitama-minuma', 'name': 'さいたま市見沼区コミュニティバス',
        'region': '埼玉県・さいたま市見沼区周辺',
        'latitude': 35.94, 'longitude': 139.657, 'radius_km': 18,
        'url': 'https://api.gtfs-data.jp/v2/organizations/saitamacity/feeds/minumakucommunitybus/files/feed.zip?rid=current',
        'credit_url': 'https://gtfs-data.jp/search?target_feed=saitamacity%2Aminumakucommunitybus',
        'license': 'CC BY 4.0',
    },
    {
        'id': 'saitama-kumagaya', 'name': '熊谷市ゆうゆうバス',
        'region': '埼玉県・熊谷市周辺', 'latitude': 36.148,
        'longitude': 139.388, 'radius_km': 30,
        'url': 'https://api.gtfs-data.jp/v2/organizations/kumagayacity/feeds/yuuyuubus/files/feed.zip?rid=current',
        'credit_url': 'https://gtfs-data.jp/search?target_feed=kumagayacity%2Ayuuyuubus',
        'license': 'CC BY 4.0',
    },
    {
        'id': 'saitama-miyoshi', 'name': '三芳町みよしバス',
        'region': '埼玉県・三芳町周辺', 'latitude': 35.829,
        'longitude': 139.521, 'radius_km': 16,
        'url': 'https://api.gtfs-data.jp/v2/organizations/miyoshitown/feeds/miyo-bus/files/feed.zip?rid=current',
        'credit_url': 'https://gtfs-data.jp/search?target_feed=miyoshitown%2Amiyo-bus',
        'license': 'CC0 1.0',
    },
    # Chiba
    {
        'id': 'chiba-keisei-west', 'name': '京成バス千葉ウエスト（塩浜営業所）',
        'region': '千葉県・市川／浦安周辺',
        'latitude': 35.68, 'longitude': 139.925, 'radius_km': 26,
        'url': 'https://api.gtfs-data.jp/v2/organizations/keisei-transitbus/feeds/keiseitransitbus/files/feed.zip?rid=current',
        'credit_url': 'https://gtfs-data.jp/search?target_feed=keisei-transitbus%2Akeiseitransitbus',
        'license': 'CC BY 4.0',
    },
    {
        'id': 'chiba-nagareyama', 'name': '流山ぐりーんバス',
        'region': '千葉県・流山市周辺', 'latitude': 35.872,
        'longitude': 139.925, 'radius_km': 20,
        'url': 'https://api.gtfs-data.jp/v2/organizations/nagareyamacity/feeds/nagareyamagreenbus/files/feed.zip?rid=current',
        'credit_url': 'https://gtfs-data.jp/search?target_feed=nagareyamacity%2Anagareyamagreenbus',
        'license': 'CC BY 4.0',
    },
    {
        'id': 'chiba-narita', 'name': '成田市コミュニティバス',
        'region': '千葉県・成田市周辺', 'latitude': 35.78,
        'longitude': 140.32, 'radius_km': 30,
        'url': 'https://api.gtfs-data.jp/v2/organizations/naritacity/feeds/narita-community-bus/files/feed.zip?rid=current',
        'credit_url': 'https://gtfs-data.jp/search?target_feed=naritacity%2Anarita-community-bus',
        'license': 'CC BY 4.0',
    },
)



# Additional licensed ODPT GTFS-JP datasets. WITHLOG already has ODPT_API_KEY in
# Render. Authentication is applied ONLY on the server when a ZIP is requested.
# The operator and data edition may change; validate downloaded ZIP at runtime.
# Some operators provide data under ODPT's Basic License; show operator credit.
_GTFS_ODPT_SOURCES = (
    {'id': 'odpt-nishitokyo', 'name': '西東京バス', 'region': '東京都・八王子／あきる野／青梅',
     'latitude': 35.665, 'longitude': 139.285, 'radius_km': 58,
     'url': 'https://api.odpt.org/api/v4/files/odpt/NishiTokyoBus/NTBus.zip?date=current',
     'credit_url': 'https://ckan.odpt.org/dataset/nishi_tokyo_bus_nt_bus', 'license': 'ODPT基本ライセンス', 'odpt_required': True},
    {'id': 'odpt-keio', 'name': '京王バス', 'region': '東京都・多摩／新宿／八王子周辺',
     'latitude': 35.668, 'longitude': 139.48, 'radius_km': 64,
     'url': 'https://api.odpt.org/api/v4/files/odpt/KeioBus/AllLines.zip?date=current',
     'credit_url': 'https://ckan.odpt.org/dataset/keio_bus_all_lines', 'license': 'ODPT基本ライセンス', 'odpt_required': True},
    {'id': 'odpt-kanto', 'name': '関東バス', 'region': '東京都・中野／杉並／武蔵野周辺',
     'latitude': 35.705, 'longitude': 139.62, 'radius_km': 31,
     'url': 'https://api.odpt.org/api/v4/files/odpt/KantoBus/AllLines.zip?date=current',
     'credit_url': 'https://ckan.odpt.org/dataset/kanto_bus_all_lines', 'license': 'ODPT基本ライセンス', 'odpt_required': True},
    {'id': 'odpt-odakyu', 'name': '小田急バス', 'region': '東京都・三鷹／調布／世田谷周辺',
     'latitude': 35.664, 'longitude': 139.579, 'radius_km': 32,
     'url': 'https://api.odpt.org/api/v4/files/odpt/OdakyuBus/AIILines.zip?date=current',
     'credit_url': 'https://ckan.odpt.org/dataset/odakyu_bus_aii_lines', 'license': 'ODPT基本ライセンス', 'odpt_required': True},
    {'id': 'odpt-toei-gtfs', 'name': '都営バス', 'region': '東京都・23区周辺',
     'latitude': 35.688, 'longitude': 139.76, 'radius_km': 29,
     'url': 'https://api-public.odpt.org/api/v4/files/Toei/data/ToeiBus-GTFS.zip',
     'credit_url': 'https://ckan.odpt.org/dataset/b_bus_gtfs_jp-toei', 'license': '公共交通オープンデータ（東京都交通局）'},
    {'id': 'odpt-yokohama', 'name': '横浜市営バス', 'region': '神奈川県・横浜市周辺',
     'latitude': 35.45, 'longitude': 139.62, 'radius_km': 36,
     'url': 'https://api.odpt.org/api/v4/files/odpt/YokohamaMunicipal/Bus.zip?date=current',
     'credit_url': 'https://ckan.odpt.org/dataset/yokohama_municipal_bus', 'license': 'ODPT基本ライセンス', 'odpt_required': True},
    {'id': 'odpt-kawasaki-city', 'name': '川崎市バス', 'region': '神奈川県・川崎市周辺',
     'latitude': 35.567, 'longitude': 139.69, 'radius_km': 25,
     'url': 'https://api.odpt.org/api/v4/files/odpt/TransportationBureau_CityOfKawasaki/AllLines.zip?date=current',
     'credit_url': 'https://ckan.odpt.org/dataset/transportation_bureau_city_of_kawasaki_all_lines', 'license': 'ODPT基本ライセンス', 'odpt_required': True},
    {'id': 'odpt-rinko', 'name': '川崎鶴見臨港バス', 'region': '神奈川県・川崎／横浜市鶴見区周辺',
     'latitude': 35.523, 'longitude': 139.695, 'radius_km': 25,
     'url': 'https://api.odpt.org/api/v4/files/odpt/KawasakiTsurumiRinkoBus/allrinko.zip?date=current',
     'credit_url': 'https://ckan.odpt.org/dataset/', 'license': 'ODPT基本ライセンス', 'odpt_required': True},
    {'id': 'odpt-keiseitransit', 'name': '京成トランジットバス', 'region': '千葉県・市川／浦安周辺',
     'latitude': 35.69, 'longitude': 139.93, 'radius_km': 23,
     'url': 'https://api.odpt.org/api/v4/files/odpt/KeiseiTransitBus/AllLines.zip?date=current',
     'credit_url': 'https://ckan.odpt.org/dataset/', 'license': 'CC BY 4.0', 'odpt_required': True},
    {'id': 'odpt-gunma', 'name': '群馬バス', 'region': '群馬県・高崎／前橋周辺',
     'latitude': 36.32, 'longitude': 139.02, 'radius_km': 56,
     'url': 'https://api.odpt.org/api/v4/files/odpt/GunmaBus/AllLines.zip?date=current',
     'credit_url': 'https://ckan.odpt.org/dataset/', 'license': 'CC BY 4.0', 'odpt_required': True},
    {'id': 'odpt-kanetsu', 'name': '関越交通', 'region': '群馬県・前橋／渋川／沼田周辺',
     'latitude': 36.50, 'longitude': 139.03, 'radius_km': 68,
     'url': 'https://api.odpt.org/api/v4/files/odpt/Kan_etsuTransportation/AllLines.zip?date=current',
     'credit_url': 'https://ckan.odpt.org/dataset/', 'license': 'CC BY 4.0', 'odpt_required': True},
    {'id': 'odpt-takushoku-local', 'name': '北海道拓殖バス（一般路線）', 'region': '北海道・帯広／十勝',
     'latitude': 42.93, 'longitude': 143.20, 'radius_km': 95,
     'url': 'https://api.odpt.org/api/v4/files/odpt/HokkaidoTakushokuBus/Takusyoku_regular_line.zip?date=current',
     'credit_url': 'https://www.takubus.com/', 'license': 'ODPT基本ライセンス', 'odpt_required': True},
    {'id': 'odpt-takushoku-highway', 'name': '北海道拓殖バス（都市間）', 'region': '北海道・帯広／十勝',
     'latitude': 42.93, 'longitude': 143.20, 'radius_km': 112,
     'url': 'https://api.odpt.org/api/v4/files/odpt/HokkaidoTakushokuBus/Takusyoku_highway_line.zip?date=current',
     'credit_url': 'https://www.takubus.com/', 'license': 'ODPT基本ライセンス', 'odpt_required': True},
)

# Open-licensed regional feeds in northern Kanto. These cover selected routes,
# not all buses in Tochigi/Ibaraki. URLs are listed in the GTFS repository.
_GTFS_REMOTE_SOURCES += (
    {'id': 'ibaraki-hitachinaka', 'name': 'ひたちなか市スマイルあおぞらバス',
     'region': '茨城県・ひたちなか／勝田', 'latitude': 36.396, 'longitude': 140.535,
     'radius_km': 27,
     'url': 'https://api.gtfs-data.jp/v2/organizations/hitachinakacity/feeds/Hitachinaka-smileaozorabus/files/feed.zip?rid=current',
     'credit_url': 'https://gtfs-data.jp/', 'license': 'CC BY 4.0'},
    {'id': 'tochigi-nikko', 'name': '日光市営バス',
     'region': '栃木県・日光／今市周辺', 'latitude': 36.719, 'longitude': 139.697,
     'radius_km': 55,
     'url': 'https://api.gtfs-data.jp/v2/organizations/nikkocity/feeds/nikkocity/files/feed.zip?rid=current',
     'credit_url': 'https://www.city.nikko.lg.jp/kurashi_tetsuzuki/bus_kokyokotsu/1/7943.html',
     'license': 'CC BY 4.0'},
    {'id': 'tochigi-nasu', 'name': '那須町町民バス',
     'region': '栃木県・那須町周辺', 'latitude': 37.018, 'longitude': 140.121,
     'radius_km': 32,
     'url': 'https://api.gtfs-data.jp/v2/organizations/nasutown/feeds/nasutown/files/feed.zip?rid=current',
     'credit_url': 'https://www.town.nasu.lg.jp/0085/info-0000001422-1.html',
     'license': 'CC BY 4.0'},
    {'id': 'tochigi-nasushiobara', 'name': '那須塩原市地域バス',
     'region': '栃木県・那須塩原／黒磯周辺', 'latitude': 36.97, 'longitude': 140.05,
     'radius_km': 42,
     'url': 'https://api.gtfs-data.jp/v2/organizations/nasushiobaracity/feeds/chiikibasu/files/feed.zip?rid=current',
     'credit_url': 'https://gtfs-data.jp/', 'license': 'CC BY 4.0'},
    {'id': 'tochigi-otawara', 'name': '大田原市営バス',
     'region': '栃木県・大田原市周辺', 'latitude': 36.87, 'longitude': 140.00,
     'radius_km': 34,
     'url': 'https://api.gtfs-data.jp/v2/organizations/otawaracity/feeds/Ohtawaracitybus/files/feed.zip?rid=current',
     'credit_url': 'https://gtfs-data.jp/', 'license': 'CC BY 4.0'},
)

# Hokkaido Open Data Platform (HODA): requires the provider's usage-purpose
# registration before use. Do not fetch these feeds until the operator has
# completed that registration and explicitly enabled them in Render.
# Sources are an allowlist; clients cannot submit remote ZIP URLs.
_GTFS_HODA_SOURCES = (
    {
        'id': 'hoda-chuo', 'name': '北海道中央バス', 'region': '北海道・札幌／小樽周辺',
        'latitude': 43.065, 'longitude': 141.350, 'radius_km': 100,
        'url': 'https://ckan.hoda.jp/dataset/24d1dd70-5395-4d6b-b41f-0d83e8eabdb9/resource/dbadfccc-670e-49b9-be77-c3f346ee3160/download/hokkaido_chuo.zip',
        'credit_url': 'https://ckan.hoda.jp/dataset/gtfs-data/resource/dbadfccc-670e-49b9-be77-c3f346ee3160',
        'license': 'CC BY 4.0', 'registration_required': True,
    },
    {
        'id': 'hoda-express', 'name': '北海道の高速・都市間バス（共同運行事業者）',
        'region': '北海道・主要都市間', 'latitude': 43.065, 'longitude': 141.350,
        'radius_km': 460,
        'url': 'https://ckan.hoda.jp/dataset/24d1dd70-5395-4d6b-b41f-0d83e8eabdb9/resource/ccfd2358-c804-4cfe-b4fe-278c3f035c64/download/hokkaido-express_bus.zip',
        'credit_url': 'https://ckan.hoda.jp/dataset/gtfs-data',
        'license': 'CC BY 4.0', 'registration_required': True,
    },
    {
        'id': 'hoda-jotetsu', 'name': 'じょうてつバス', 'region': '北海道・札幌周辺',
        'latitude': 43.05, 'longitude': 141.34, 'radius_km': 45,
        'url': 'https://ckan.hoda.jp/dataset/24d1dd70-5395-4d6b-b41f-0d83e8eabdb9/resource/fef98fef-6fe2-472f-bde3-9d4f0a509a4a/download/joutetsu.zip',
        'credit_url': 'https://ckan.hoda.jp/dataset/gtfs-data/resource/fef98fef-6fe2-472f-bde3-9d4f0a509a4a',
        'license': 'CC BY 4.0', 'registration_required': True,
    },
)
# The following two links are published by HODA with a CC BY licence.
# They remain disabled until HODA usage registration is completed.
_GTFS_HODA_SOURCES += (
    {
        'id': 'hoda-donan', 'name': '道南バス', 'region': '北海道・室蘭／苫小牧周辺',
        'latitude': 42.35, 'longitude': 141.02, 'radius_km': 115,
        'url': 'https://ckan.hoda.jp/dataset/24d1dd70-5395-4d6b-b41f-0d83e8eabdb9/resource/a70d369c-405c-4c25-996c-c70aa53682bc/download/dounan_bus.zip',
        'credit_url': 'https://ckan.hoda.jp/dataset/gtfs-data/resource/a70d369c-405c-4c25-996c-c70aa53682bc',
        'license': 'CC BY 4.0', 'registration_required': True,
    },
    {
        'id': 'hoda-sorachi', 'name': '空知中央バス', 'region': '北海道・滝川／砂川周辺',
        'latitude': 43.56, 'longitude': 141.91, 'radius_km': 60,
        'url': 'https://ckan.hoda.jp/dataset/24d1dd70-5395-4d6b-b41f-0d83e8eabdb9/resource/671debb1-44c5-4dea-99eb-be693911c50c/download/sorachi_chuo_bus.zip',
        'credit_url': 'https://ckan.hoda.jp/dataset/gtfs-data/resource/671debb1-44c5-4dea-99eb-be693911c50c',
        'license': 'CC BY 4.0', 'registration_required': True,
    },
)

# Additional published GTFS ZIP links in the HODA GTFS catalog. Registration
# gating is the same as for the original HODA sources above.  These are
# geographically scoped: the presence of a source never guarantees every stop.
_GTFS_HODA_SOURCES += (
    {'id': 'hoda-abashiri', 'name': '網走バス', 'region': '北海道・網走／女満別',
     'latitude': 44.02, 'longitude': 144.27, 'radius_km': 82,
     'url': 'https://ckan.hoda.jp/dataset/24d1dd70-5395-4d6b-b41f-0d83e8eabdb9/resource/c84abf64-f7ba-4d22-8cc1-acac7adbdc6f/download/abashiri_bus.zip',
     'credit_url': 'https://ckan.hoda.jp/dataset/gtfs-data', 'license': 'CC BY 4.0', 'registration_required': True},
    {'id': 'hoda-akan', 'name': '阿寒バス', 'region': '北海道・釧路／阿寒',
     'latitude': 43.05, 'longitude': 144.08, 'radius_km': 110,
     'url': 'https://ckan.hoda.jp/dataset/24d1dd70-5395-4d6b-b41f-0d83e8eabdb9/resource/e3bb6e27-d2bb-4925-a42c-adb5f49bb924/download/akan_bus.zip',
     'credit_url': 'https://ckan.hoda.jp/dataset/gtfs-data', 'license': 'CC BY 4.0', 'registration_required': True},
    {'id': 'hoda-asahikawa', 'name': '旭川電気軌道', 'region': '北海道・旭川／東神楽',
     'latitude': 43.767, 'longitude': 142.37, 'radius_km': 68,
     'url': 'https://ckan.hoda.jp/dataset/24d1dd70-5395-4d6b-b41f-0d83e8eabdb9/resource/41ea2ac6-c6e4-47b2-9c1c-b482feaee17c/download/asahikawa_denki.zip',
     'credit_url': 'https://ckan.hoda.jp/dataset/gtfs-data', 'license': 'CC BY 4.0', 'registration_required': True},
    {'id': 'hoda-atsuma', 'name': 'あつまバス', 'region': '北海道・厚真／苫小牧',
     'latitude': 42.73, 'longitude': 141.88, 'radius_km': 65,
     'url': 'https://ckan.hoda.jp/dataset/24d1dd70-5395-4d6b-b41f-0d83e8eabdb9/resource/40e699d6-03c7-4191-b328-5e9c13841ab2/download/atsuma_bus.zip',
     'credit_url': 'https://ckan.hoda.jp/dataset/gtfs-data', 'license': 'CC BY 4.0', 'registration_required': True},
    {'id': 'hoda-bankei', 'name': 'ばんけいバス', 'region': '北海道・札幌市西部',
     'latitude': 43.03, 'longitude': 141.28, 'radius_km': 21,
     'url': 'https://ckan.hoda.jp/dataset/24d1dd70-5395-4d6b-b41f-0d83e8eabdb9/resource/889906b8-eb1a-41c3-a7b3-75cd69aa891f/download/bankei_bus.zip',
     'credit_url': 'https://ckan.hoda.jp/dataset/gtfs-data', 'license': 'CC BY 4.0', 'registration_required': True},
    {'id': 'hoda-engan', 'name': '沿岸バス', 'region': '北海道・留萌／羽幌',
     'latitude': 44.05, 'longitude': 141.65, 'radius_km': 152,
     'url': 'https://ckan.hoda.jp/dataset/24d1dd70-5395-4d6b-b41f-0d83e8eabdb9/resource/0dd30c37-4d45-4a23-8f86-12b74f6e65e1/download/engan_bus.zip',
     'credit_url': 'https://ckan.hoda.jp/dataset/gtfs-data', 'license': 'CC BY 4.0', 'registration_required': True},
    {'id': 'hoda-furano', 'name': 'ふらのバス', 'region': '北海道・富良野',
     'latitude': 43.34, 'longitude': 142.38, 'radius_km': 60,
     'url': 'https://ckan.hoda.jp/dataset/24d1dd70-5395-4d6b-b41f-0d83e8eabdb9/resource/3623aa5b-7d0b-4621-a3c8-b09e55863d27/download/furano_bus.zip',
     'credit_url': 'https://ckan.hoda.jp/dataset/gtfs-data', 'license': 'CC BY 4.0', 'registration_required': True},
    {'id': 'hoda-kushiro', 'name': 'くしろバス', 'region': '北海道・釧路',
     'latitude': 42.98, 'longitude': 144.38, 'radius_km': 75,
     'url': 'https://ckan.hoda.jp/dataset/24d1dd70-5395-4d6b-b41f-0d83e8eabdb9/resource/dd2557d2-39f9-4e03-8703-117c64eaabe2/download/kushiro_bus.zip',
     'credit_url': 'https://ckan.hoda.jp/dataset/gtfs-data', 'license': 'CC BY 4.0', 'registration_required': True},
    {'id': 'hoda-dohoku', 'name': '道北バス', 'region': '北海道・旭川／上川／名寄',
     'latitude': 43.78, 'longitude': 142.37, 'radius_km': 145,
     'url': 'https://ckan.hoda.jp/dataset/24d1dd70-5395-4d6b-b41f-0d83e8eabdb9/resource/a89a7707-f346-45e7-8f98-0da0f3332531/download/dohoku_bus.zip',
     'credit_url': 'https://ckan.hoda.jp/dataset/gtfs-data', 'license': 'CC BY 4.0', 'registration_required': True},
    {'id': 'hoda-hokumon', 'name': '北紋バス', 'region': '北海道・紋別',
     'latitude': 44.35, 'longitude': 143.35, 'radius_km': 100,
     'url': 'https://ckan.hoda.jp/dataset/24d1dd70-5395-4d6b-b41f-0d83e8eabdb9/resource/226fe0ae-79af-4971-b15f-332770cdc9c1/download/hokumon_bus.zip',
     'credit_url': 'https://ckan.hoda.jp/dataset/gtfs-data', 'license': 'CC BY 4.0', 'registration_required': True},
    {'id': 'hoda-soya', 'name': '宗谷バス', 'region': '北海道・稚内／宗谷',
     'latitude': 45.41, 'longitude': 141.67, 'radius_km': 165,
     'url': 'https://ckan.hoda.jp/dataset/24d1dd70-5395-4d6b-b41f-0d83e8eabdb9/resource/04e3efd7-29fd-4295-ab8d-d27933f94bbc/download/soya_bus.zip',
     'credit_url': 'https://ckan.hoda.jp/dataset/gtfs-data', 'license': 'CC BY 4.0', 'registration_required': True},
    {'id': 'hoda-iwanai', 'name': '岩内町コミュニティバス', 'region': '北海道・岩内',
     'latitude': 42.98, 'longitude': 140.51, 'radius_km': 34,
     'url': 'https://ckan.hoda.jp/dataset/24d1dd70-5395-4d6b-b41f-0d83e8eabdb9/resource/a3be17ab-40ab-4b7d-9051-03562baf2ed4/download/iwanaicho_com.zip',
     'credit_url': 'https://ckan.hoda.jp/dataset/gtfs-data', 'license': 'CC BY 4.0', 'registration_required': True},
    {'id': 'hoda-rankoshi', 'name': '蘭越町コミュニティバス', 'region': '北海道・蘭越／ニセコ',
     'latitude': 42.80, 'longitude': 140.52, 'radius_km': 47,
     'url': 'https://ckan.hoda.jp/dataset/24d1dd70-5395-4d6b-b41f-0d83e8eabdb9/resource/595f0db5-9e55-43a5-8b85-74c3edcd7da7/download/rankoshicho_com.zip',
     'credit_url': 'https://ckan.hoda.jp/dataset/gtfs-data', 'license': 'CC BY 4.0', 'registration_required': True},
)

_GTFS_HODA_REGISTER_URL = 'https://forms.gle/BhaWhWDUqnwm8WHq9'


def _gtfs_hoda_enabled():
    # Both controls must be explicit. The ODPT API key is not used here.
    return (os.environ.get('GTFS_AUTO_PUBLIC', '1') != '0'
            and os.environ.get('GTFS_HODA_REGISTERED', '0') == '1')


def _gtfs_distance(a, b, c, d):
    la1, la2 = _gtfs_math.radians(a), _gtfs_math.radians(c)
    x = (_gtfs_math.sin((la2-la1)/2)**2 + _gtfs_math.cos(la1)*_gtfs_math.cos(la2)
         * _gtfs_math.sin(_gtfs_math.radians(d-b)/2)**2)
    return 12742000 * _gtfs_math.asin(min(1, _gtfs_math.sqrt(max(0, x))))


def _gtfs_source_candidates(lat, lon, operator_hint=''):
    result = []
    custom = Path(os.environ.get('GTFS_BUS_PATH', 'static/gtfs/bus.zip'))
    if custom.is_file():
        result.append({'id': 'custom', 'name': '設置済みGTFS', 'region': 'ローカルフィード',
                       'path': custom, 'credit_url': '', 'license': 'フィード提供元の条件に従う'})
    extra_dir = Path(os.environ.get('GTFS_BUS_DIR', 'static/gtfs'))
    if extra_dir.is_dir():
        for file in sorted(extra_dir.glob('*.zip'))[:12]:
            if file.resolve() == custom.resolve():
                continue
            result.append({'id': 'local-' + file.stem, 'name': file.stem, 'region': 'ローカルフィード',
                           'path': file, 'credit_url': '', 'license': 'フィード提供元の条件に従う'})
    if os.environ.get('GTFS_AUTO_PUBLIC', '1') != '0':
        for source in _GTFS_REMOTE_SOURCES:
            if _gtfs_distance(lat, lon, source['latitude'], source['longitude']) <= source['radius_km'] * 1000:
                result.append(source)
    if _gtfs_hoda_enabled():
        for source in _GTFS_HODA_SOURCES:
            if _gtfs_distance(lat, lon, source['latitude'], source['longitude']) <= source['radius_km'] * 1000:
                result.append(source)
    if os.environ.get('GTFS_AUTO_PUBLIC', '1') != '0':
        for source in _GTFS_ODPT_SOURCES:
            if source.get('odpt_required') and not os.getenv('ODPT_API_KEY', '').strip():
                continue
            if _gtfs_distance(lat, lon, source['latitude'], source['longitude']) <= source['radius_km'] * 1000:
                result.append(source)
    # The actual boarding company's data takes precedence, then nearby sources.
    # Avoid a province-wide dataset shadowing an operator at the selected stop.
    def priority(src):
        hint = re.sub(r'[\s　()（）・]', '', str(operator_hint or ''))
        name = re.sub(r'[\s　()（）・]', '', str(src.get('name', '')))
        match = bool(hint and name and (hint in name or name in hint))
        # "Hokkaido express" is widespread; use it only after local sources.
        broad = src.get('id') == 'hoda-express'
        distance = _gtfs_distance(lat, lon, src.get('latitude', lat), src.get('longitude', lon))
        return (0 if match else 1, 1 if broad else 0, distance)
    result.sort(key=priority)
    return result


# Date-aware ODPT versions from the published resource catalog. The endpoint's
# ?date=current can point to an uploaded FUTURE edition, so an effective-date
# choice is essential for today's bus timetable. These are release identifiers,
# not manually invented bus times. A fixed edition failing to download falls
# back to the ordinary current feed, which is still calendar-checked.
_GTFS_ODPT_VERSION_DATES = {
    'odpt-nishitokyo': ('20261001', '20261216', '20261229', '20270104'),
    'odpt-keio': ('20261201',),
    'odpt-kanto': ('20261014',),
    'odpt-odakyu': ('20260924',),
    'odpt-kawasaki-city': ('20261101',),
    'odpt-yokohama': ('20261101',),
}

# Historical editions can be supplied from a persistent, operator-approved directory.
# Format: GTFS_ARCHIVE_DIR/<source_id>/<edition>.zip . We never fabricate past service.
# Render's /tmp is ephemeral; use a persistent disk or include appropriately licensed
# archive files in the deployed project when historical timetable access is needed.
def _gtfs_available_editions(source, selected_day=None):
    result = [source]
    if source.get('odpt_required') and selected_day:
        published = _GTFS_ODPT_VERSION_DATES.get(source.get('id'), ())
        requested_key = selected_day.strftime('%Y%m%d')
        eligible = [key for key in published if key <= requested_key]
        if eligible:
            from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
            parts = urlsplit(source['url'])
            qs = dict(parse_qsl(parts.query))
            version = max(eligible)
            qs['date'] = version
            dated_url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(qs), ''))
            result.insert(0, {**source, 'id': source['id'] + '--edition--' + version,
                              'base_source_id': source['id'], 'edition': version,
                              'url': dated_url, 'name': source['name'] + '（指定日対応版）'})
    root = Path(os.environ.get('GTFS_ARCHIVE_DIR', 'static/gtfs/history'))
    source_id = str(source.get('id', ''))
    if not re.fullmatch(r'[a-zA-Z0-9_-]{1,100}', source_id):
        return result
    archive_dir = root / source_id
    if archive_dir.is_dir():
        for path in sorted(archive_dir.glob('*.zip'), reverse=True)[:8]:
            if path.is_file() and path.stat().st_size <= _GTFS_MAX_ARCHIVE_BYTES:
                result.append({**source, 'path': path,
                               'id': source_id + '--history--' + path.stem,
                               'base_source_id': source_id,
                               'edition': path.stem,
                               'name': source['name'] + '（保存版）'})
    return result


def _gtfs_matching_editions(latitude, longitude, operator_hint='', selected_day=None):
    return [edition for source in _gtfs_source_candidates(latitude, longitude, operator_hint)
            for edition in _gtfs_available_editions(source, selected_day)]


def _gtfs_day_covered(feed, selected_date):
    key = selected_date.strftime('%Y%m%d')
    return bool(feed['valid_from'] and feed['valid_until']
                and feed['valid_from'] <= key <= feed['valid_until'])


def _gtfs_first_available_day(feed):
    # Find an actual service day, not just calendar bounds.
    start = feed.get('valid_from')
    if not start:
        return None
    try:
        current = datetime.strptime(start, '%Y%m%d').date()
    except ValueError:
        return None
    for i in range(366):
        candidate = current + timedelta(days=i)
        if not _gtfs_day_covered(feed, candidate):
            break
        if any(_gtfs_active(feed, service, candidate) for service in
               set(feed['calendars']) | {key[0] for key in feed['exceptions']}):
            return candidate.isoformat()
    return None


def _gtfs_download_remote(source):
    # Never accept a URL supplied by a user or query parameter (SSRF protection).
    cache_root = Path(os.environ.get('GTFS_CACHE_DIR', '/tmp/withlog_gtfs'))
    cache_root.mkdir(parents=True, exist_ok=True)
    cache_file = cache_root / (source['id'] + '.zip')
    if cache_file.is_file() and time.time() - cache_file.stat().st_mtime < _GTFS_REFRESH_SECONDS:
        return cache_file
    download_url = source['url']
    if source.get('odpt_required'):
        # Only an allowlisted ODPT endpoint receives this token. Never log the URL.
        token = os.environ.get('ODPT_API_KEY', '').strip()
        if not token:
            raise ValueError('ODPT API key is not configured')
        from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
        parts = urlsplit(download_url)
        if parts.scheme != 'https' or parts.netloc != 'api.odpt.org':
            raise ValueError('Invalid ODPT feed host')
        qs = dict(parse_qsl(parts.query, keep_blank_values=True))
        qs['acl:consumerKey'] = token
        download_url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(qs), ''))
    req = _gtfs_urlrequest.Request(download_url, headers={
        'User-Agent': 'WITHLOG-GTFS-Viewer/1.0 (public timetable cache)', 'Accept': 'application/zip'})
    try:
        with _gtfs_urlrequest.urlopen(req, timeout=9) as response:
            declared_length = int(response.headers.get('Content-Length', '0') or 0)
            if declared_length > _GTFS_MAX_ARCHIVE_BYTES:
                raise ValueError('GTFS ZIP exceeds size limit')
            payload = response.read(_GTFS_MAX_ARCHIVE_BYTES + 1)
            if len(payload) > _GTFS_MAX_ARCHIVE_BYTES or not payload.startswith(b'PK'):
                raise ValueError('GTFS ZIP is invalid or too large')
        # Validate ZIP before atomically replacing a previously cached copy.
        with _gtfs_zipfile.ZipFile(_gtfs_io.BytesIO(payload)) as archive:
            if archive.testzip() is not None:
                raise ValueError('GTFS ZIP integrity check failed')
            if sum(f.file_size for f in archive.infolist()) > _GTFS_MAX_UNCOMPRESSED:
                raise ValueError('GTFS expanded data too large')
        tmp = cache_file.with_suffix('.tmp')
        tmp.write_bytes(payload)
        tmp.replace(cache_file)
    except Exception:
        # A previous download is still usable only if its service calendar covers the requested day.
        if not cache_file.is_file():
            raise
    return cache_file


def _gtfs_parse(path, source):
    stat = path.stat()
    identity = (str(path.resolve()), stat.st_mtime_ns, stat.st_size)
    cached = _GTFS_CACHE.get(source['id'])
    if cached and cached['identity'] == identity:
        _GTFS_CACHE[source['id']] = _GTFS_CACHE.pop(source['id'])
        return cached['feed']
    if stat.st_size > _GTFS_MAX_ARCHIVE_BYTES:
        raise ValueError('GTFS ZIP exceeds size limit')
    with _gtfs_zipfile.ZipFile(path) as archive:
        names = {n.rsplit('/', 1)[-1].lower(): n for n in archive.namelist() if not n.endswith('/')}
        required = ('stops.txt', 'routes.txt', 'trips.txt', 'stop_times.txt')
        if any(n not in names for n in required):
            raise ValueError('GTFS required files are missing')
        if sum(f.file_size for f in archive.infolist()) > _GTFS_MAX_UNCOMPRESSED:
            raise ValueError('GTFS expanded data too large')
        def read(name):
            if name not in names:
                return []
            with archive.open(names[name]) as file:
                return list(_gtfs_csv.DictReader(_gtfs_io.TextIOWrapper(file, encoding='utf-8-sig', newline='')))
        def stream_rows(name):
            # Do not allocate a second entire stop_times.txt table in memory.
            if name not in names:
                return
            with archive.open(names[name]) as file:
                yield from _gtfs_csv.DictReader(_gtfs_io.TextIOWrapper(
                    file, encoding='utf-8-sig', newline=''))
        indexed = []
        for row in read('stops.txt'):
            try:
                lat, lon = float(row['stop_lat']), float(row['stop_lon'])
                if -90 <= lat <= 90 and -180 <= lon <= 180:
                    indexed.append((row, lat, lon))
            except (KeyError, ValueError, TypeError):
                continue
        routes = {r['route_id']:r for r in read('routes.txt') if r.get('route_id')}
        trips = {t['trip_id']:t for t in read('trips.txt') if t.get('trip_id')}
        agencies = {a.get('agency_id',''):a for a in read('agency.txt')}
        calendars = {c['service_id']:c for c in read('calendar.txt') if c.get('service_id')}
        exceptions = {(e.get('service_id'),e.get('date')):e.get('exception_type') for e in read('calendar_dates.txt')}
        times = {}
        trip_stop_rows = {}
        for original in stream_rows('stop_times.txt'):
            sid, tid = original.get('stop_id'), original.get('trip_id')
            if sid and tid in trips:
                # Compact fields are sufficient for timetable and route sequence.
                # Other GTFS-JP optional columns can be large and are not used.
                row = {key: original.get(key) for key in
                       ('stop_id','trip_id','departure_time','arrival_time','stop_sequence')}
                times.setdefault(sid,[]).append(row)
                trip_stop_rows.setdefault(tid,[]).append(row)
        dates = [row.get('start_date','') for row in calendars.values()]
        dates.extend(e[1] for e in exceptions if e[1])
        ends = [row.get('end_date','') for row in calendars.values()]
        ends.extend(e[1] for e in exceptions if e[1])
        stop_lookup = {r.get('stop_id'): (r, lat, lon) for r, lat, lon in indexed if r.get('stop_id')}
        for trip_rows in trip_stop_rows.values():
            trip_rows.sort(key=lambda r: int(r.get('stop_sequence') or 0))
        result = dict(stops=indexed, stop_lookup=stop_lookup, trip_stop_rows=trip_stop_rows, routes=routes, trips=trips, agencies=agencies,
                      calendars=calendars, exceptions=exceptions, times=times,
                      feed_name=source['name'], credit_url=source['credit_url'], license=source['license'],
                      valid_from=min(dates) if dates else '', valid_until=max(ends) if ends else '')
    _GTFS_CACHE.pop(source['id'], None)
    _GTFS_CACHE[source['id']] = {'identity':identity, 'feed':result}
    while len(_GTFS_CACHE) > 2:
        _GTFS_CACHE.pop(next(iter(_GTFS_CACHE)))
    return result


def _gtfs_active(feed, service, day):
    key = day.strftime('%Y%m%d')
    override = feed['exceptions'].get((service,key))
    if override is not None:
        return override == '1'
    cal = feed['calendars'].get(service)
    return bool(cal and cal.get('start_date','') <= key <= cal.get('end_date','')
                and cal.get(day.strftime('%A').lower()) == '1')


@app.get('/api/traffic/bus/timetable/sources')
def get_gtfs_public_sources():
    def public_source(src, enabled=True):
        return {**{key: value for key, value in src.items()
                   if key not in ('url', 'latitude', 'longitude', 'radius_km')},
                'enabled': enabled, 'coverage': '対象地域周辺（全路線保証なし）'}
    return {'auto_enabled': os.environ.get('GTFS_AUTO_PUBLIC', '1') != '0',
            'hoda_enabled': _gtfs_hoda_enabled(),
            'hoda_registration_url': _GTFS_HODA_REGISTER_URL,
            'sources': [public_source(src) for src in _GTFS_REMOTE_SOURCES]
                       + [public_source(src, _gtfs_hoda_enabled()) for src in _GTFS_HODA_SOURCES]
                       + [public_source(src, bool(os.getenv('ODPT_API_KEY', '').strip())
                          or not src.get('odpt_required')) for src in _GTFS_ODPT_SOURCES],
            'note': ('HODA配布GTFSは利用前登録が必要です。登録後にRenderで '
                     'GTFS_HODA_REGISTERED=1 を設定してください。公開データでも最新運行状況とは限りません。') }


# On-demand feed diagnostics. No arbitrary URLs are accepted by this endpoint.
# Checks are cached to avoid repeated downloads from public servers.
_GTFS_STATUS_CACHE = {}
_GTFS_STATUS_TTL = 600

@app.get('/api/traffic/bus/timetable/source-check/{source_id}')
def check_gtfs_source(source_id: str):
    sources = {src['id']: src for src in (*_GTFS_REMOTE_SOURCES, *_GTFS_HODA_SOURCES, *_GTFS_ODPT_SOURCES)}
    src = sources.get(source_id)
    if src is None:
        raise HTTPException(status_code=404, detail='GTFS提供元が見つかりません')
    if src.get('registration_required') and not _gtfs_hoda_enabled():
        return {'id':source_id, 'state':'registration_required',
                'note':'HODAの利用登録とRenderでのGTFS_HODA_REGISTERED=1の設定が必要です。',
                'registration_url':_GTFS_HODA_REGISTER_URL}
    if os.environ.get('GTFS_AUTO_PUBLIC','1') == '0':
        return {'id':source_id,'state':'disabled','note':'GTFS_AUTO_PUBLIC=0で公開フィード取得が無効です。'}
    now = time.monotonic()
    with _GTFS_LOCK:
        cached = _GTFS_STATUS_CACHE.get(source_id)
        if cached and now - cached['checked_at'] < _GTFS_STATUS_TTL:
            return {**cached['result'], 'cached':True}
        try:
            path = _gtfs_download_remote(src)
            feed = _gtfs_parse(path,src)
            today = datetime.now(_GTFSZoneInfo('Asia/Tokyo')).strftime('%Y%m%d')
            start, end = feed['valid_from'], feed['valid_until']
            valid = bool(start and end and start <= today <= end)
            result = {'id':source_id,'state':'ready' if valid else 'out_of_date',
                'valid_from':start or None,'valid_until':end or None,
                'stop_count':len(feed['stops']),'route_count':len(feed['routes']),
                'note':'GTFSを読み込めました。時刻は予定情報です。' if valid else '取得できましたが、本日は運行カレンダーの範囲外です。',
                'checked_on':datetime.now(timezone.utc).isoformat(), 'cached':False}
        except Exception as exc:
            print('[GTFS CHECK]',source_id,type(exc).__name__,flush=True)
            result = {'id':source_id,'state':'error',
                'note':'GTFS ZIPを取得または解析できませんでした。配布元やRenderログを確認してください。',
                'checked_on':datetime.now(timezone.utc).isoformat(),'cached':False}
        _GTFS_STATUS_CACHE[source_id] = {'checked_at':time.monotonic(),'result':result}
        return result


# Stop sequences from independently licensed GTFS feeds, nationwide where coverage exists.
# No ODPT token is used and no outside URL is accepted from the request.
@app.get('/api/traffic/bus/gtfs/route-sequences')
def get_gtfs_route_sequences(latitude: float = Query(..., ge=-90, le=90),
                             longitude: float = Query(..., ge=-180, le=180),
                             radius_m: int = Query(1500, ge=1000, le=8000)):
    sources = _gtfs_source_candidates(latitude, longitude)
    if not sources:
        return {'state':'unavailable','routes':[],
                'note':'この地域の公開GTFSは未接続です。ODPTまたは事業者の公式案内をご利用ください。'}
    choices, failures, seen = [], [], set()
    for source in sources[:8]:
        try:
            with _GTFS_LOCK:
                path = source.get('path') or _gtfs_download_remote(source)
                feed = _gtfs_parse(path, source)
        except Exception as exc:
            print('[GTFS ROUTES]', source['id'], type(exc).__name__, flush=True)
            failures.append(source['name'])
            continue
        # Show only trips from a feed whose calendar is current.
        today = datetime.now(_GTFSZoneInfo('Asia/Tokyo')).date()
        if feed['valid_from'] and feed['valid_until']:
            today_key = today.strftime('%Y%m%d')
            if not (feed['valid_from'] <= today_key <= feed['valid_until']):
                continue
        near_stop_ids = set()
        for stop, lat, lon in feed['stops']:
            if _gtfs_distance(latitude, longitude, lat, lon) <= radius_m:
                near_stop_ids.add(stop.get('stop_id'))
        if not near_stop_ids:
            continue
        trip_candidates = []
        for sid in near_stop_ids:
            for row in feed['times'].get(sid,[]):
                tid = row.get('trip_id')
                if tid and tid not in trip_candidates:
                    trip_candidates.append(tid)
                if len(trip_candidates) >= 300:
                    break
            if len(trip_candidates) >= 300:
                break
        for tid in trip_candidates:
            trip = feed['trips'].get(tid,{})
            if not _gtfs_active(feed, trip.get('service_id'), today):
                continue
            rows = feed['trip_stop_rows'].get(tid,[])
            if len(rows) < 2:
                continue
            route = feed['routes'].get(trip.get('route_id'),{})
            stops=[]
            for record in rows[:160]:
                found=feed['stop_lookup'].get(record.get('stop_id'))
                if found is None:
                    continue
                stop, lat, lon = found
                stops.append({'name':stop.get('stop_name') or '停留所名未登録',
                              'lat':lat,'lon':lon, 'pole_number':'',
                              'index':len(stops)+1})
            if len(stops) < 2:
                continue
            title=(route.get('route_short_name') or route.get('route_long_name') or
                   trip.get('trip_headsign') or '名称未登録の路線')
            signature=(source['id'],trip.get('route_id'),stops[0]['name'],stops[-1]['name'],len(stops))
            if signature in seen:
                continue
            seen.add(signature)
            agency=feed['agencies'].get(route.get('agency_id',''),{})
            choices.append({'id':source['id']+':'+str(tid), 'name':title,
                            'destination':trip.get('trip_headsign') or stops[-1]['name'],
                            'operator':agency.get('agency_name') or source['name'],
                            'source':source['name'], 'credit_url':source.get('credit_url',''),
                            'license':source.get('license',''), 'stops':stops,
                            'stop_count':len(stops)})
            if len(choices) >= 40:
                break
        if len(choices) >= 40:
            break
    return {'state':'ready' if choices else ('error' if failures else 'not_found'),
            'routes':choices,'failed_sources':failures,
            'note':'GTFSに収録された停車順序です。道路の実走行経路・リアルタイム運行情報ではありません。'
                   if choices else 'この地点の近くで有効なGTFSの停車順序が見つかりませんでした。'}


# Nationwide GTFS stop matching. Providers remain the explicit licensed allowlist.
# Use the exact feed stop_id after user confirmation rather than mixing nearby platforms.
def _gtfs_stop_key(value):
    import unicodedata
    return re.sub(r'[\s\u3000()（）・\-ー]+', '', unicodedata.normalize('NFKC', str(value or '')).lower())


def _gtfs_matching_feeds(latitude, longitude):
    return _gtfs_source_candidates(latitude, longitude)


@app.get('/api/traffic/bus/gtfs/stop-candidates')
def gtfs_stop_candidates(latitude: float = Query(..., ge=-90, le=90),
                         longitude: float = Query(..., ge=-180, le=180),
                         name: str = Query('', max_length=120),
                         radius_m: int = Query(1000, ge=100, le=2000),
                         day: Optional[date] = None,
                         operator: str = Query('', max_length=120)):
    selected_day = day or datetime.now(_GTFSZoneInfo('Asia/Tokyo')).date()
    sources = _gtfs_matching_editions(latitude, longitude, operator, selected_day)
    if not sources:
        return {'state': 'unavailable', 'candidates': [], 'sources': [], 'failed_sources': [],
                'note': 'この地域に接続されたGTFS提供元がありません。公式時刻表をご確認ください。'}
    found, loaded, failed = [], [], []
    target = _gtfs_stop_key(name)
    started_at = time.monotonic()
    for idx, src in enumerate(sources):
        if idx >= 1 and operator and any(
            c['match'] == 'exact' and c['date_covered'] and c['has_timetable_records']
            and c['distance_m'] <= 300
            and (_gtfs_stop_key(operator) in _gtfs_stop_key(c['source'])
                 or _gtfs_stop_key(c['source']) in _gtfs_stop_key(operator))
            for c in found):
            break
        if idx >= 2 and time.monotonic() - started_at > 23:
            break
        # A strongly matching current-date stop should not require scanning
        # every transit operator in a dense city before responding.
        if idx >= 2 and any(c['match'] == 'exact' and c['date_covered']
                           and c['has_timetable_records'] and c['distance_m'] <= 300
                           for c in found):
            break
        # Bound upstream requests, including when unrelated providers time out.
        if idx >= 7:
            break
        try:
            with _GTFS_LOCK:
                path = src.get('path') or _gtfs_download_remote(src)
                feed = _gtfs_parse(path, src)
        except Exception as exc:
            print('[GTFS MATCH]', src['id'], type(exc).__name__, flush=True)
            failed.append(src['name'])
            continue
        covered = _gtfs_day_covered(feed, selected_day)
        loaded.append({'id': src['id'], 'name': src['name'], 'date_covered': covered,
                       'valid_from': feed['valid_from'], 'valid_until': feed['valid_until']})
        for stop, lat, lon in feed['stops']:
            dist = _gtfs_distance(latitude, longitude, lat, lon)
            if dist > radius_m: continue
            key = _gtfs_stop_key(stop.get('stop_name'))
            same = bool(target and key == target)
            similar = bool(target and key and (target in key or key in target))
            found.append({'source_id': src['id'], 'source': src['name'],
                          'stop_id': stop.get('stop_id'), 'name': stop.get('stop_name') or '名称未登録',
                          'stop_code': stop.get('stop_code') or '', 'platform': stop.get('platform_code') or '',
                          'latitude': lat, 'longitude': lon, 'distance_m': round(dist),
                          'has_timetable_records': bool(feed['times'].get(stop.get('stop_id'))),
                          'date_covered': covered, 'valid_from': feed['valid_from'],
                          'valid_until': feed['valid_until'],
                          'match': 'exact' if same else 'similar' if similar else 'nearby',
                          '_sort': (0 if covered else 1, 0 if same else 1 if similar else 2, dist)})
    found.sort(key=lambda x: x['_sort'])
    for row in found: row.pop('_sort', None)
    state = 'ready' if found else 'error' if failed and not loaded else 'no_match'
    return {'state': state, 'candidates': found[:65], 'sources': loaded, 'failed_sources': failed,
            'note': ('候補の事業者・乗り場を確認して選択してください。近い停留所が同じ乗り場とは限りません。'
                     if found else '検索範囲内でGTFS停留所が見つかりませんでした。名称・座標・データ収録範囲をご確認ください。')}


@app.get('/api/traffic/bus/gtfs/stop-timetable')
def gtfs_selected_stop_timetable(latitude: float = Query(..., ge=-90, le=90),
                                  longitude: float = Query(..., ge=-180, le=180),
                                  source_id: str = Query(..., max_length=120),
                                  stop_id: str = Query(..., max_length=250),
                                  day: Optional[date] = None,
                                  route: str = Query('', max_length=160),
                                  destination: str = Query('', max_length=160)):
    """Date-specific departures for one verified GTFS pole.

    Optional route/destination filters run on the COMPLETE stop timetable before
    the response is capped, so filtering never silently loses a late service.
    Times above 24:00 remain attached to their GTFS service date in JST.
    """
    tz = _GTFSZoneInfo('Asia/Tokyo')
    requested = day or datetime.now(tz).date()
    if abs((requested - datetime.now(tz).date()).days) > 30:
        raise HTTPException(status_code=400, detail='検索日は前後30日以内を指定してください')
    source = next((s for s in _gtfs_matching_editions(latitude, longitude,
                                                       selected_day=requested)
                   if s['id'] == source_id), None)
    if source is None:
        raise HTTPException(status_code=404, detail='このエリアでは利用できないGTFS提供元です')
    try:
        with _GTFS_LOCK:
            path = source.get('path') or _gtfs_download_remote(source)
            feed = _gtfs_parse(path, source)
    except Exception as exc:
        print('[GTFS STOP TIMETABLE]', source_id, type(exc).__name__, flush=True)
        return {'state': 'source_error', 'departures': [],
                'note': 'GTFSの取得に失敗しました。提供元の接続状況を確認してください。'}
    point = feed['stop_lookup'].get(stop_id)
    if not point or _gtfs_distance(latitude, longitude, point[1], point[2]) > 2000:
        raise HTTPException(status_code=404, detail='指定停留所が付近のGTFSに見つかりません')
    stop = point[0]
    key = requested.strftime('%Y%m%d')
    meta = {'source': source['name'], 'license': source['license'],
            'credit_url': source['credit_url'], 'stop_name': stop.get('stop_name'),
            'stop_id': stop_id, 'date': requested.isoformat(),
            'timezone': 'Asia/Tokyo',
            'valid_from': feed['valid_from'], 'valid_until': feed['valid_until']}
    if not (feed['valid_from'] <= key <= feed['valid_until']):
        return {**meta, 'state': 'out_of_range', 'departures': [],
                'suggested_date': _gtfs_first_available_day(feed),
                'note': 'この日付に有効なGTFS版が見つかりません。運休を意味しません。旧版データが公開・保存されていれば追加できます。'}
    records = feed['times'].get(stop_id, [])
    if not records:
        return {**meta, 'state': 'no_stop_times', 'departures': [],
                'note': '停留所は収録されていますが、発着時刻データが登録されていません。'}
    all_departures = []
    midnight = datetime.combine(requested, datetime.min.time(), tzinfo=tz)
    for record in records:
        trip = feed['trips'].get(record.get('trip_id'), {})
        if not _gtfs_active(feed, trip.get('service_id'), requested):
            continue
        stamp = record.get('departure_time') or record.get('arrival_time') or ''
        parts = stamp.split(':')
        try:
            if len(parts) != 3:
                continue
            hh, mm, ss = map(int, parts)
            if not (0 <= hh <= 47 and 0 <= mm < 60 and 0 <= ss < 60):
                continue
        except (ValueError, TypeError):
            continue
        route_row = feed['routes'].get(trip.get('route_id'), {})
        agency = feed['agencies'].get(route_row.get('agency_id', ''), {})
        scheduled_at = midnight + timedelta(hours=hh, minutes=mm, seconds=ss)
        all_departures.append({
            'time': f'{hh:02d}:{mm:02d}',
            'departure_at': scheduled_at.isoformat(),
            'route': route_row.get('route_short_name') or route_row.get('route_long_name') or '系統未登録',
            'destination': trip.get('trip_headsign') or '行先未登録',
            'operator': agency.get('agency_name') or source['name'],
            'stop': stop.get('stop_name'),
        })
    all_departures.sort(key=lambda x: (x['departure_at'], x['route'], x['destination']))
    route_options = sorted({str(x['route']) for x in all_departures})
    destination_options = sorted({str(x['destination']) for x in all_departures})
    route_filter = (route or '').strip()
    destination_filter = (destination or '').strip()
    filtered = [x for x in all_departures
                if (not route_filter or x['route'] == route_filter)
                and (not destination_filter or x['destination'] == destination_filter)]
    now = datetime.now(tz)
    upcoming_departures = []
    if requested == now.date():
        upcoming_departures = [row for row in filtered
                               if datetime.fromisoformat(row['departure_at']) >= now][:5]
    visible_limit = 650
    return {**meta, 'state': 'ready' if filtered else 'no_service',
            'departures': filtered[:visible_limit],
            'total_departures': len(filtered), 'all_departure_count': len(all_departures),
            'truncated': len(filtered) > visible_limit,
            'route_options': route_options, 'destination_options': destination_options,
            'selected_route': route_filter, 'selected_destination': destination_filter,
            'next_departure': upcoming_departures[0] if upcoming_departures else None,
            'upcoming_departures': upcoming_departures,
            'note': ('GTFSの予定時刻です。遅延・運休などのリアルタイム情報は反映しません。' if filtered
                     else '停留所は見つかりましたが、指定日に運行する便は登録されていません。')}


@app.get('/api/traffic/bus/timetable')
def get_gtfs_bus_timetable(latitude: float = Query(...,ge=-90,le=90),
                           longitude: float = Query(...,ge=-180,le=180),
                           day: Optional[date] = None):
    tz = _GTFSZoneInfo('Asia/Tokyo')
    requested = day or datetime.now(tz).date()
    if abs((requested-datetime.now(tz).date()).days)>30:
        raise HTTPException(status_code=400, detail='検索日は前後30日以内を指定してください')
    sources = _gtfs_source_candidates(latitude,longitude)
    if not sources:
        return {'state':'unavailable', 'departures':[],
                'note':'このエリアのGTFS時刻表はまだ未接続です。事業者の公式時刻表をご確認ください。',
                'supported_areas':[s['region'] for s in _GTFS_REMOTE_SOURCES],
                'registration_url': _GTFS_HODA_REGISTER_URL}
    departures, matches, failures, usable = [], 0, [], []
    for src in sources:
        try:
            with _GTFS_LOCK:
                path = src.get('path') or _gtfs_download_remote(src)
                feed = _gtfs_parse(path,src)
        except Exception as exc:
            print('[GTFS] Unable to load',src['id'],type(exc).__name__,flush=True)
            failures.append(src['name'])
            continue
        key = requested.strftime('%Y%m%d')
        if not (feed['valid_from'] <= key <= feed['valid_until']):
            continue
        usable.append({'name':feed['feed_name'],'credit_url':feed['credit_url'],
                       'license':feed['license'],'valid_until':feed['valid_until']})
        nearby = []
        for stop, lat, lon in feed['stops']:
            distance = _gtfs_distance(latitude,longitude,lat,lon)
            if distance <= 180:
                nearby.append((distance,stop))
        nearby.sort(key=lambda t:t[0])
        matches += len(nearby)
        for distance, stop in nearby[:12]:
            for record in feed['times'].get(stop.get('stop_id'),[]):
                trip = feed['trips'].get(record.get('trip_id'),{})
                if not _gtfs_active(feed,trip.get('service_id'),requested):
                    continue
                stamp = record.get('departure_time') or record.get('arrival_time') or ''
                parts = stamp.split(':')
                try:
                    if len(parts)!=3:continue
                    hh,mm,ss = (int(t) for t in parts)
                    if not (0<=hh<=47 and 0<=mm<60 and 0<=ss<60): continue
                except ValueError:
                    continue
                route = feed['routes'].get(trip.get('route_id'),{})
                agency = feed['agencies'].get(route.get('agency_id',''),{})
                departures.append(dict(time=f'{hh:02d}:{mm:02d}',
                    route=route.get('route_short_name') or route.get('route_long_name') or '系統未登録',
                    destination=trip.get('trip_headsign') or '行先未登録',
                    operator=agency.get('agency_name') or feed['feed_name'],
                    stop=stop.get('stop_name') or '停留所名未登録',
                    distance_m=round(distance),source=feed['feed_name']))
    departures.sort(key=lambda row:(int(row['time'].split(':')[0]),int(row['time'].split(':')[1])))
    # Calculate the next scheduled departure using the entire result set, before
    # truncating rows for the timetable UI. GTFS hours 24-47 belong to the
    # following calendar day relative to the selected service date.
    now_jst = datetime.now(tz)
    upcoming_departures = []
    if requested == now_jst.date():
        service_midnight = datetime.combine(requested, datetime.min.time(), tzinfo=tz)
        for item in departures:
            hour, minute = (int(n) for n in item['time'].split(':'))
            departure_at = service_midnight + timedelta(hours=hour, minutes=minute)
            if departure_at >= now_jst:
                upcoming_departures.append({
                    'time': item['time'], 'route': item['route'],
                    'destination': item['destination'], 'stop': item['stop'],
                    'departure_at': departure_at.isoformat(),
                })
                if len(upcoming_departures) >= 3:
                    break
    next_departure = upcoming_departures[0] if upcoming_departures else None
    note = ('時刻は公開GTFSに記録された予定時刻です。遅延・運休は反映されません。'
            if departures else ('公開GTFSの取得に失敗しました。公式時刻表をご確認ください。'
            if failures and not usable else '近隣の停留所に該当日のGTFS運行便がありません。公式時刻表をご確認ください。'))
    return {'state':'ready' if departures else 'error' if failures and not usable else 'empty',
            'date':requested.isoformat(),'departures':departures[:120],
            'next_departure': next_departure, 'upcoming_departures': upcoming_departures, 'timezone': 'Asia/Tokyo',
            'matched_stops':matches,'feeds':usable,'failed_sources':failures,
            'feed_name':'・'.join(feed['name'] for feed in usable), 'note':note}
