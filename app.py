import os, re, asyncio, tempfile
from datetime import datetime
from functools import wraps
from pathlib import Path
from functools import lru_cache
from uuid import uuid4
from bson.objectid import ObjectId
from dotenv import load_dotenv
from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify,current_app,Blueprint,abort
import secrets, time
from flask_pymongo import PyMongo
from werkzeug.utils import secure_filename
from pymongo.errors import DuplicateKeyError
from werkzeug.security import generate_password_hash, check_password_hash
from datetime import datetime, timezone
from datetime import datetime, timedelta,date
import requests
from urllib.parse import urlencode
from pymongo import MongoClient, ReturnDocument
from uploader import *
import io, hashlib
import cloudinary
from PIL import Image, ImageOps
import random
import cloudinary.api
import cloudinary.uploader
import mimetypes
import re,threading
from flask import (
    Response,
    abort,
    request,
    stream_with_context,
)

from pymongo.errors import DuplicateKeyError
from uploader import (
    telegram_range_stream,
)
from flask_session import Session
load_dotenv()
from utils import *
def compute_spend_time(start, end ,name):
    return f"⏳⏳ {name}: {end - start:.3f} seconds"
def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)
app = Flask(__name__, static_url_path='/static')
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "2048"))
app.config["MONGO_URI"] = os.getenv("MONGO_URI", "mongodb://localhost:27017/render_server")
mongo_client = MongoClient(os.getenv("MONGO_URI"))
MONGO_DB_NAME = os.getenv("MONGO_DB_NAME", "anime_db")
try:
    init_comments_table()
    print("[DB] comments table OK")
except Exception as e:
    print("[DB] comments table init failed:", e)
start = time.time()

app.config["SESSION_TYPE"] = "mongodb"
app.config["SESSION_MONGODB"] = mongo_client
app.config["SESSION_MONGODB_DB"] = MONGO_DB_NAME
app.config["SESSION_MONGODB_COLLECT"] = "flask_sessions"

app.config["SESSION_PERMANENT"] = True
# Session-ий хугацаа:
#   - нэвтэрснээс хойш SESSION_BASE_DAYS (2) хоногт салгана
#   - анги худалдан авах бүрт үлдсэн хугацаан дээр PURCHASE_SESSION_BONUS_DAYS (3) хоног нэмнэ
#   - гэхдээ одооноос SESSION_MAX_DAYS (30) хоногоос хэтрэхгүй
# Бодит хугацааг session["expires_at"]-аар доорх hook шалгана. Cookie / Mongo-гийн
# PERMANENT_SESSION_LIFETIME нь зөвхөн дээд хязгаар.
SESSION_BASE_DAYS = 4
PURCHASE_SESSION_BONUS_DAYS = 3
SESSION_MAX_DAYS = 30
PURCHASE_SESSION_BONUS_SINCE = datetime(2026, 12, 21)   # UTC; үүнээс өмнө төлсөнд сунгалтгүй
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=SESSION_MAX_DAYS)
# Хүсэлт бүрт хугацааг сунгахгүй (доорх hook)
app.config["SESSION_REFRESH_EACH_REQUEST"] = False

app.config["SECRET_KEY"] = os.getenv("FLASK_SECRET_KEY",'1234qwerasdfzxcvuiop')

app.config.update(
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)

Session(app)


@app.before_request
def enforce_absolute_session_lifetime():
    """session["expires_at"] өнгөрвөл идэвхтэй байсан ч салгана."""
    if not session.get("user_id"):
        return
    now = time.time()
    login_at = session.get("login_at")
    if not login_at:
        # Бүх login session.clear() хийгээд user_id тавьдаг тул энэ нь нэвтэрсний дараах
        # анхны хүсэлт (эсвэл энэ өөрчлөлтөөс өмнөх хуучин session — тэр мөчөөс тоолно)
        session["login_at"] = login_at = now
    expires_at = session.get("expires_at")
    if not expires_at:
        expires_at = float(login_at) + SESSION_BASE_DAYS * 86400
        session["expires_at"] = expires_at
    if now > float(expires_at):
        session.clear()   # login_required / get_current_user нэвтрэх хуудас руу илгээнэ


def extend_session_for_purchase(purchase_id):
    """
    Төлөгдсөн худалдан авалт бүрт одоогийн session-ийг PURCHASE_SESSION_BONUS_DAYS
    хоногоор сунгана (одооноос SESSION_MAX_DAYS хүртэл). Нэг худалдан авалт нэг л удаа
    тооцогдоно — purchases.session_extended тэмдгийг атомаар авна.
    """
    if not purchase_id or not session.get("user_id"):
        return
    claimed = purchases_collection.update_one(
        {"_id": purchase_id, "status": "paid",
         # Энэ боломж нэмэгдэхээс өмнөх худалдан авалтад сунгалт өгөхгүй
         "paid_at": {"$gte": PURCHASE_SESSION_BONUS_SINCE},
         "user_id": {"$in": _id_variants(session["user_id"])},
         "session_extended": {"$ne": True}},
        {"$set": {"session_extended": True}},
    )
    if not claimed.modified_count:
        return
    now = time.time()
    current = float(session.get("expires_at") or now)
    session["expires_at"] = min(max(current, now) + PURCHASE_SESSION_BONUS_DAYS * 86400,
                                now + SESSION_MAX_DAYS * 86400)
PROFILE_IMAGE_MAX_MB = 5
AVATAR_DIR = os.path.join(app.static_folder, "avatars")
_IMG_EXT = (".webp", ".png", ".jpg", ".jpeg")


@lru_cache(maxsize=1)
def list_default_avatars():
    """Хавтсыг нэг л удаа уншина (процесс эхлэхэд / анхны дуудалтад)."""
    try:
        return tuple(sorted(
            f for f in os.listdir(AVATAR_DIR) if f.lower().endswith(_IMG_EXT)
        ))
    except FileNotFoundError:
        return ()


@lru_cache(maxsize=4096)
def default_avatar_for(user_id: str):
    """Нэг user_id үргэлж нэг ижил avatar авна. Үр дүнг мөн cache хийнэ."""
    files = list_default_avatars()
    if not files:
        return None
    idx = int(hashlib.md5(user_id.encode()).hexdigest(), 16) % len(files)
    return "/static/avatars/" + files[idx]


def _to_query_id(uid: str):
    try:
        return ObjectId(uid)
    except Exception:
        return uid


def attach_user_info(items: list[dict]) -> list[dict]:
    ids = list({str(c["user_id"]) for c in items})
    qids = [_to_query_id(i) for i in ids]

    users = {}
    for u in users_collection.find(
        {"_id": {"$in": qids}},
        {"name": 1, "nickname": 1, "profile_image_url": 1},
    ):
        users[str(u["_id"])] = u

    for c in items:
        uid = str(c["user_id"])
        u = users.get(uid, {})
        own = (u.get("profile_image_url") or "").strip()
        c["avatar"] = own if own else default_avatar_for(uid)
        c["user_name"] = u.get("nickname") or "Хэрэглэгч"
        c.pop("user_id", None)
    return items


api_key_verify=os.getenv("api_key_verify", "")
verify_url=os.getenv("verify_url",'')

mongo_db = mongo_client[MONGO_DB_NAME]
# * MONGO DB COLLECTIONS >>--- --- -- -> >>--- --- -- -> >>--- --- -- -> >>--- --- -- -> >>--- --- -- -> >>--- --- -- -> >>--- --- -- -> 

videos_collection = mongo_db["videos"]
anime_collection = mongo_db["anime"]
files_collection = mongo_db["files"]

zip_files = mongo_db["zip_files"]
purchases_collection = mongo_db['purchases']
#watch_history_collection = mongo_db['watch_history']
users_collection = mongo_db.users
genres_collection = mongo_db.genres
home_slides_collection = mongo_db.home_slides
bundles_collection = mongo_db.bundles   # admin-ийн багц (жишээ: "Christopher Nolan-ий кинонууд")
DOWNLOAD_CATEGORIES = {
    "game", "software", "application",
    "document", "ebook", "other"
}
end = time.time()
print(compute_spend_time(start,end, "starting..."))
MAX_COVER_SIZE = 5 * 1024 * 1024
VERCEL_RANGE_SIZE = 12 * 1024 * 1024  # 8 MB TELEGRAM butsaah hemjee 1 udaagiin
ACTIVE_TTL = 90  # секунд. ping ирэхгүй бол сесс дууссанд тооцно
        
AHEAD = 400          # секунд: одоогийн байрлалаас урагш зөвшөөрөх хэмжээ
BEHIND = 400         # секунд: буцаж үзэх зөвшөөрөл
HEAD = 3 * 1024 * 1024
TAIL = 8 * 1024 * 1024
STRIKE_LIMIT = 4
VBR_SLACK = 0.5      # pos-ийн 50%-ийг нэмж хүлцэнэ (байт→секунд тооцооны VBR алдаа)
STRIKES = {}         # token -> [цагууд]
from collections import deque

WINDOW = 10          # секунд
MAX_REQ = 12         # цонх дотор зөвшөөрөх хүсэлт (seek хурдан гүйлгэхэд хүрэхгүй байхаар)
HARD_MAX_REQ = 30    # үүнээс давбал token-ийг хүчингүй болгоно
REQS = {}            # token -> deque(цагууд)
REQS_LOCK = threading.Lock()

RATE_OK, RATE_SLOW, RATE_REVOKE = 0, 1, 2
from flask import Response


@app.route("/robots.txt")
def robots():
    return Response(
        """User-agent: *
Allow: /

Disallow: /admin/
Disallow: /api/
Disallow: /payment/

Sitemap: https://nirgee.tech/sitemap.xml
""",
        mimetype="text/plain"
    )
def check_rate(token):
    """
    RATE_OK     = зөвшөөрнө
    RATE_SLOW   = MAX_REQ давсан: 429 буцааж түр хүлээлгэнэ (token хэвээр)
    RATE_REVOKE = HARD_MAX_REQ давсан: token хүчингүй
    """
    now = time.time()
    with REQS_LOCK:
        q = REQS.setdefault(token, deque())
        while q and now - q[0] > WINDOW:
            q.popleft()
        q.append(now)
        n = len(q)
    if n > HARD_MAX_REQ:
        return RATE_REVOKE
    if n > MAX_REQ:
        return RATE_SLOW
    return RATE_OK

def revoke_token(token):
    REQS.pop(token, None)
    users_collection.update_one(
        {"playback.token": token},
        {"$unset": {"playback": ""}},
    )


ALLOWED_FILE_EXTENSIONS = {
    ".pdf",
    ".rar",
    ".zip",
}

ALLOWED_PRICE_TYPES = {"free", "base","plus", "pro"}
ALLOWED_AGE_RATINGS = {"all", "13+", "18+"}
ALLOWED_COUNTRIES = {"japan", "usa", "uk", "china", "korea", "other"}
def clean_choice(value, allowed, default):
    value = (value or "").strip().lower()
    return value if value in allowed else default
def allowed_upload_file(
    filename
):
    extension = (
        Path(filename)
        .suffix
        .lower()
    )

    return (
        extension
        in ALLOWED_FILE_EXTENSIONS
    )


def allowed_file(filename):

    ext = os.path.splitext(
        filename
    )[1].lower()

    return ext in ALLOWED_FILE_EXTENSIONS

home_slides_collection.create_index(
    [
        ("active", 1),
        ("sequence", 1),
    ]
)
genres_collection.create_index(
    "name",
    unique=True,
)

pending_auth_collection = mongo_db.pending_auth
# Утасны дугаар давхардахгүй — гэхдээ зөвхөн утастай хэрэглэгчид. Email-ээр
# бүртгүүлсэн хэрэглэгчид phone талбаргүй байна (олон хэрэглэгч утасгүй байж болно).
# Хуучин бүх doc-д хамаарах "phone_1" unique index-ийг нэг удаа partial болгож солино.
PHONE_INDEX_NAME = "phone_unique_if_set"


def _ensure_phone_index():
    try:
        old = users_collection.index_information().get("phone_1")
        if old and not old.get("partialFilterExpression"):
            try:
                users_collection.drop_index("phone_1")
                print("🔧 users.phone_1 index-ийг устгалаа (partial unique болгоно)")
            except Exception as e:   # өөр worker түрүүлж устгасан байж болно
                print("phone_1 drop warning:", e)
        users_collection.create_index(
            "phone",
            name=PHONE_INDEX_NAME,
            unique=True,
            partialFilterExpression={"phone": {"$type": "string"}},
        )
    except Exception as e:
        print("Mongo phone index warning:", e)


_ensure_phone_index()
pending_auth_collection.create_index(
    "expires_at",
    expireAfterSeconds=0,
)
def parse_iso_datetime(value):
    if not value:
        return None

    try:
        return datetime.fromisoformat(
            value.replace(
                "Z",
                "+00:00",
            )
        )
    except Exception:
        return None


def valid_phone(phone):
    return bool(
        re.fullmatch(
            r"\d{8}",
            phone,
        )
    )
metadata = {
    "anime_id": "123",
    "title": "Episode 1",
    "episode": 1,
    "telegram_channel_id": -1001234567890,
    "telegram_message_id": 55,
    "file_name": "episode_1.mp4",
    "file_size": 123456789,
    "active": True,
}





PROFILE_IMAGE_SCALE = int(
    os.getenv("PROFILE_IMAGE_SCALE", "100")
)

PROFILE_IMAGE_CROP = os.getenv(
    "PROFILE_IMAGE_CROP",
    "fit"
)
PROFILE_IMAGE_QUALITY = os.getenv(
    "PROFILE_IMAGE_QUALITY"
)
@app.context_processor
def inject_profile_settings():
    return {
        "PROFILE_IMAGE_SCALE": PROFILE_IMAGE_SCALE
    }
mongo = PyMongo(app)

cloudinary.config(
    cloud_name=os.getenv("CLOUDINARY_CLOUD_NAME"),
    api_key=os.getenv("CLOUDINARY_API_KEY"),
    api_secret=os.getenv("CLOUDINARY_API_SECRET"),
    secure=True,
)

config = cloudinary.config()
print("CLOUDINARY_URL:", bool(os.getenv("CLOUDINARY_URL")))
print("API key loaded:", bool(config.api_key))
print("API secret loaded:", bool(config.api_secret))

ALLOWED_IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}
def serialize_anime(anime):
    genre_ids = anime.get(
        "genre_ids",
        []
    )
    return {
        "id": str(anime["_id"]),
        "name": anime.get("name", ""),
        "description": anime.get("description", ""),
        "active": anime.get("active", True),
        "name_mn": anime.get("name_mn", ""),
        "related_anime_ids": [
            str(value)
            for value in anime.get("related_anime_ids", [])
        ],
        "anime_type": anime.get("anime_type", "tv"),
        "episodes": anime.get("episodes"),

        "status": anime.get("status", "finished"),
        "price_type" : anime.get("price_type" , 'free') , 
        'age_rating': anime.get("age_rating" , 'all'),
        'country' : anime.get('country', 'japan'),
        "aired_from": (
            anime.get("aired_from").strftime("%Y-%m-%d")
            if anime.get("aired_from")
            else ""
        ),
        "genre_ids": [
            str(genre_id)
            for genre_id in genre_ids
        ],
        "aired_to": (
            anime.get("aired_to").strftime("%Y-%m-%d")
            if anime.get("aired_to")
            else ""
        ),

        "premiered": anime.get("premiered", ""),
        "broadcast": anime.get("broadcast", ""),
        "producers": anime.get("producers", ""),
        "writers": anime.get("writers", ""),
        "licensors": anime.get("licensors", ""),
        "studios": anime.get("studios", ""),

        "image_url": anime.get("image_url", ""),
        "image_public_id": anime.get("image_public_id", ""),
    }

with app.app_context():
    try:
        # phone index-ийг _ensure_phone_index() (partial unique) хариуцна
        mongo.db.users.create_index("email", unique=True, sparse=True)
    except Exception as exc:
        print("Mongo index warning:", exc)


def normalize_phone(phone):
    import re

    phone = str(phone or "").strip()

    # +, space, -, () гэх мэт бүгдийг авна
    phone = re.sub(r"\D", "", phone)

    # +97685963616 -> 97685963616
    # 97685963616 -> 85963616
    if phone.startswith("976") and len(phone) == 11:
        phone = phone[3:]

    # Mongo-д хадгалах final format
    if len(phone) != 8:
        return None

    return f"+976{phone}"

def display_phone(phone):
    return phone[4:] if phone and phone.startswith("+976") else (phone or "")

import random

def get_random_anonymous_avatar():
    avatars = [
        'https://res.cloudinary.com/gchtspsh/image/upload/v1791511351/girl.png',
        'https://res.cloudinary.com/gchtspsh/image/upload/v1791511349/ghost.png',
        'https://res.cloudinary.com/gchtspsh/image/upload/v1791511350/sailor.png',
        'https://res.cloudinary.com/gchtspsh/image/upload/v1791511348/schoolgirl.png',
        'https://res.cloudinary.com/gchtspsh/image/upload/v1791511348/student.png',
        'https://res.cloudinary.com/gchtspsh/image/upload/v1791511347/woman.png',
        'https://res.cloudinary.com/gchtspsh/image/upload/v1791511347/woman_1.png',
        'https://res.cloudinary.com/gchtspsh/image/upload/v1791511347/student_1.png',
        'https://res.cloudinary.com/gchtspsh/image/upload/v1791511346/nerd.png',
        'https://res.cloudinary.com/gchtspsh/image/upload/v1791511346/otaku.png'
    ]
    
    return random.choice(avatars)

def get_random_video_screenshot(video_path, duration):
    if not duration or float(duration) <= 240:
        return None

    second = random.randint(240, min(480, int(float(duration)) - 1))

    try:
        result = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel", "error",
                "-ss", str(second),
                "-i", video_path,
                "-frames:v", "1",
                "-vf", "scale=1280:-2",
                "-q:v", "5",
                "-f", "image2pipe",
                "-vcodec", "mjpeg",
                "pipe:1",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=45,
            check=True,
        )

        if result.stdout:
            return {
                "second": second,
                "image_bytes": result.stdout,
            }

    except (subprocess.SubprocessError, OSError) as exc:
        print("Screenshot error:", exc)

    return None

def admin_phones():
    raw = os.getenv("ADMIN_PHONES", "85963616")
    values = set()
    for item in raw.split(","):
        phone = normalize_phone(item.strip())
        if phone:
            values.add(phone)
    return values


def is_admin(user):
    return bool(user and user.get("phone") in admin_phones())


def current_user():
    try:
        return mongo.db.users.find_one({"_id": ObjectId(session.get("user_id"))})
    except Exception:
        return None


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user():
            session.clear()
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapper


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = current_user()
        if not user:
            session.clear()
            return redirect(url_for("login"))
        if not is_admin(user):
            flash("Энэ хэсэгт зөвхөн admin хэрэглэгч нэвтэрнэ.", "danger")
            return redirect(url_for("dashboard"))
        return fn(*args, **kwargs)
    return wrapper

VIDEO_INDEX = {}
import uuid

def build_video_index(anime_list):
    global VIDEO_INDEX

    VIDEO_INDEX = {}

    for anime in anime_list:
        for video in anime.get("videos", []):
            video["anime"] = {
                "id": anime.get("id"),
                "name": anime.get("name"),
                "image_url": anime.get("image_url"),
                "description": anime.get("description"),
            }

            VIDEO_INDEX[int(video["id"])] = video
from flask import abort, render_template

def get_current_user():
    user_id = session.get("user_id")

    if not user_id:
        return None

    try:
        return users_collection.find_one(
            {
                "_id": ObjectId(user_id),
            }
        )
    except Exception:
        return None
@app.route("/admin/home-slides")
@admin_required
def home_slides_admin_page():

    return render_template(
        "home_slides_admin.html"
    )

def upload_image_to_cloudinary(
    image_bytes,
    folder_name="anime_screenshots",
    image_format="webp",
    compress=True,
    quality=75,
    max_width=1280,
):
    try:
        if image_format not in ("webp", "original"):
            raise ValueError("image_format нь webp эсвэл original байна.")

        image = Image.open(io.BytesIO(image_bytes))
        image = ImageOps.exif_transpose(image)
        original_format = (image.format or "JPEG").upper()

        if original_format not in ("JPEG", "PNG", "WEBP"):
            original_format = "PNG"

        if compress and image.width > max_width:
            new_height = round(image.height * max_width / image.width)
            image = image.resize(
                (max_width, new_height),
                Image.Resampling.LANCZOS
            )

        output = io.BytesIO()

        if image_format == "webp":
            if image.mode not in ("RGB", "RGBA"):
                image = image.convert("RGBA" if "A" in image.getbands() else "RGB")

            image.save(
                output,
                format="WEBP",
                quality=quality if compress else 100,
                method=6,
                lossless=not compress,
            )
            extension = "webp"

        else:
            if original_format == "JPEG":
                if image.mode != "RGB":
                    image = image.convert("RGB")

                image.save(
                    output,
                    format="JPEG",
                    quality=quality if compress else 95,
                    optimize=True,
                )
                extension = "jpg"

            elif original_format == "PNG":
                image.save(
                    output,
                    format="PNG",
                    optimize=compress,
                )
                extension = "png"

            else:
                image.save(
                    output,
                    format="WEBP",
                    quality=quality if compress else 100,
                    method=6,
                    lossless=not compress,
                )
                extension = "webp"

        output.seek(0)
        processed_bytes = output.getvalue()

        result = cloudinary.uploader.upload(
            processed_bytes,
            folder=folder_name,
            public_id=f"img_{uuid4().hex}",
            resource_type="image",
            format=extension,
            overwrite=False,
        )

        return {
            "url": result["secure_url"],
            "public_id": result["public_id"],
            "format": extension,
            "size": len(processed_bytes),
        }

    except Exception as exc:
        print("Cloudinary image upload error:", exc)
        return None


@app.route(
    "/api/admin/home-slides",
    methods=["GET"],
)
@admin_required
def api_home_slides_list():

    slides = list(
        home_slides_collection.find(
            {}
        ).sort(
            [
                ("sequence", 1),
                ("_id", -1),
            ]
        )
    )

    results = []

    for slide in slides:

        results.append({
            "id": str(
                slide["_id"]
            ),

            "title":
                slide.get(
                    "title",
                    ""
                ),

            "subtitle":
                slide.get(
                    "subtitle",
                    ""
                ),

            "image_url":
                slide.get(
                    "image_url",
                    ""
                ),

            "image_public_id":
                slide.get(
                    "image_public_id",
                    ""
                ),

            "link_url":
                slide.get(
                    "link_url",
                    ""
                ),

            "sequence":
                slide.get(
                    "sequence",
                    10
                ),

            "active":
                slide.get(
                    "active",
                    True
                ),
        })

    return jsonify({
        "ok": True,
        "results": results,
    })

@app.route(
    "/api/admin/home-slides/create",
    methods=["POST"],
)
@admin_required
def api_home_slide_create():

    data = request.get_json(
        silent=True
    ) or {}

    image_url = str(
        data.get("image_url")
        or ""
    ).strip()

    if not image_url:

        return jsonify({
            "ok": False,
            "error": "Banner зураг оруулна уу.",
        }), 400


    title = str(
        data.get("title")
        or ""
    ).strip()

    subtitle = str(
        data.get("subtitle")
        or ""
    ).strip()

    link_url = str(
        data.get("link_url")
        or ""
    ).strip()

    image_public_id = str(
        data.get("image_public_id")
        or ""
    ).strip()


    try:

        sequence = int(
            data.get(
                "sequence",
                10
            )
            or 10
        )

    except Exception:

        sequence = 10


    now = utcnow()


    result = home_slides_collection.insert_one({
        "title": title,

        "subtitle": subtitle,

        "image_url": image_url,

        "image_public_id":
            image_public_id,

        "link_url": link_url,

        "sequence": sequence,

        "active": bool(
            data.get(
                "active",
                True
            )
        ),

        "created_at": now,

        "updated_at": now,
    })


    return jsonify({
        "ok": True,

        "id": str(
            result.inserted_id
        ),
    })


@app.route(
    "/api/admin/home-slides/<slide_id>",
    methods=["PUT"],
)
@admin_required
def api_home_slide_update(
    slide_id
):

    if not ObjectId.is_valid(
        slide_id
    ):

        return jsonify({
            "ok": False,
            "error": "Slide ID буруу байна.",
        }), 400


    data = request.get_json(
        silent=True
    ) or {}


    image_url = str(
        data.get("image_url")
        or ""
    ).strip()


    if not image_url:

        return jsonify({
            "ok": False,
            "error": "Banner зураг оруулна уу.",
        }), 400


    try:

        sequence = int(
            data.get(
                "sequence",
                10
            )
            or 10
        )

    except Exception:

        sequence = 10


    result = home_slides_collection.update_one(
        {
            "_id": ObjectId(
                slide_id
            )
        },

        {
            "$set": {

                "title":
                    str(
                        data.get("title")
                        or ""
                    ).strip(),

                "subtitle":
                    str(
                        data.get("subtitle")
                        or ""
                    ).strip(),

                "image_url":
                    image_url,

                "image_public_id":
                    str(
                        data.get(
                            "image_public_id"
                        )
                        or ""
                    ).strip(),

                "link_url":
                    str(
                        data.get("link_url")
                        or ""
                    ).strip(),

                "sequence":
                    sequence,

                "active":
                    bool(
                        data.get(
                            "active",
                            True
                        )
                    ),

                "updated_at":
                    utcnow(),
            }
        }
    )


    if not result.matched_count:

        return jsonify({
            "ok": False,
            "error": "Slide олдсонгүй.",
        }), 404


    return jsonify({
        "ok": True,
    })

@app.route(
    "/api/admin/home-slides/<slide_id>",
    methods=["DELETE"],
)
@admin_required
def api_home_slide_delete(
    slide_id
):

    if not ObjectId.is_valid(
        slide_id
    ):

        return jsonify({
            "ok": False,
            "error": "Slide ID буруу байна.",
        }), 400


    slide = home_slides_collection.find_one(
        {
            "_id": ObjectId(
                slide_id
            )
        }
    )


    if not slide:

        return jsonify({
            "ok": False,
            "error": "Slide олдсонгүй.",
        }), 404


    # Хэрэв Cloudinary дээрх хуучин зургийг
    # delete хийхийг хүсвэл энд public_id-аар устгаж болно.
    #
    # public_id = slide.get("image_public_id")
    #
    # if public_id:
    #     cloudinary.uploader.destroy(public_id)


    home_slides_collection.delete_one(
        {
            "_id": ObjectId(
                slide_id
            )
        }
    )


    return jsonify({
        "ok": True,
    })

@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        phone = normalize_phone(request.form.get("phone"))
        nickname = (request.form.get("nickname") or "").strip()
        password = request.form.get("password") or ""
        confirm = request.form.get("confirm_password") or ""

        if not phone:
            flash("Утасны дугаар 8 оронтой байна.", "danger")
        elif not 2 <= len(nickname) <= 50:
            flash("Nickname 2-50 тэмдэгт байна.", "danger")
        elif len(password) < 6:
            flash("Нууц үг хамгийн багадаа 6 тэмдэгт байна.", "danger")
        elif password != confirm:
            flash("Нууц үг таарахгүй байна.", "danger")
        else:
            try:
                result = mongo.db.users.insert_one({
                    "phone": phone,
                    "nickname": nickname,
                    "password_hash": generate_password_hash(password),
                    "birthdate": None,
                    "bio": "",
                    "profile_image_url": None,
                    "profile_image_public_id": None,
                    "created_at": datetime.utcnow(),
                    "updated_at": datetime.utcnow(),
                })
                session["user_id"] = str(result.inserted_id)
                return redirect(url_for("dashboard"))
            except DuplicateKeyError:
                flash("Энэ утсаар бүртгэл үүссэн байна.", "danger")

        return render_template("register.html", phone=display_phone(phone), nickname=nickname)

    return render_template("register.html")

from flask import Response
from xml.etree.ElementTree import Element, SubElement, tostring, indent


@app.route("/sitemap.xml")
def sitemap():
    base_url = "https://nirgee.tech"

    root = Element("urlset", {
        "xmlns": "http://www.sitemaps.org/schemas/sitemap/0.9"
    })

    # Нүүр хуудас
    url = SubElement(root, "url")
    SubElement(url, "loc").text = f"{base_url}/"

    # MongoDB доторх бүх контент
    animes = anime_collection.find({}, {"_id": 1})

    for anime in animes:
        anime_id = str(anime["_id"])

        url = SubElement(root, "url")
        SubElement(url, "loc").text = (
            f"{base_url}/anime/{anime_id}"
        )

    indent(root, space="    ")

    xml = tostring(
        root,
        encoding="utf-8",
        xml_declaration=True
    )

    return Response(xml, mimetype="application/xml")
@app.route("/login")
def login():

    if get_current_user():
        return redirect(
            url_for("home")
        )

    return render_template(
        "login.html"
    )

# ============================================================
# ТЕСТ ЭРХ (PIN код) — TEST_LOGIN_PHONE, TEST_LOGIN_PIN env хоёулаа
# тохируулагдсан үед л ажиллана. PIN-г кодонд бичихгүй.
# ============================================================
TEST_LOGIN_PHONE = normalize_phone(os.getenv("TEST_LOGIN_PHONE", "87654321"))
TEST_LOGIN_PIN = os.getenv("TEST_LOGIN_PIN", "")
PIN_MAX_FAILS = 5
PIN_LOCK_SECONDS = 600
_pin_fails = {}   # ip -> (fail_count, locked_until)


def is_test_login_phone(phone):
    return bool(TEST_LOGIN_PHONE and TEST_LOGIN_PIN and phone == TEST_LOGIN_PHONE)


def _pin_client_ip():
    return (request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            or request.remote_addr or "?")


@app.route("/auth/pin", methods=["GET", "POST"])
def auth_pin():
    phone = session.get("pin_phone")
    if not is_test_login_phone(phone):
        return redirect(url_for("login"))

    if request.method == "GET":
        return render_template("pin.html", phone=display_phone(phone))

    ip = _pin_client_ip()
    fails, locked_until = _pin_fails.get(ip, (0, 0))
    if locked_until > time.time():
        mins = int((locked_until - time.time()) // 60) + 1
        return render_template("pin.html", phone=display_phone(phone),
                               error=f"Олон удаа буруу оруулсан. {mins} минутын дараа дахин оролдоно уу.")

    pin = request.form.get("pin") or ""
    if not secrets.compare_digest(pin.encode(), TEST_LOGIN_PIN.encode()):
        fails += 1
        # 5 удаа буруу → 10 минут түгжинэ, дараа нь тоолуур шинээр эхэлнэ
        _pin_fails[ip] = (0, time.time() + PIN_LOCK_SECONDS) if fails >= PIN_MAX_FAILS else (fails, 0)
        return render_template("pin.html", phone=display_phone(phone), error="PIN код буруу байна.")

    _pin_fails.pop(ip, None)
    user = users_collection.find_one({"phone": phone})
    session.clear()

    if user:
        # Энгийн verify.mn login-той адилхан session үүсгэнэ
        session.permanent = True
        session["user_id"] = str(user["_id"])
        session["user_name"] = user.get("nickname", "Anonymous")
        session["phone"] = phone
        session["authenticated"] = True
        session["login_at"] = time.time()
        users_collection.update_one({"_id": user["_id"]}, {"$set": {"last_login_at": utcnow()}})
        return redirect(url_for("home"))

    # Анх удаа — шинэ хэрэглэгчийн nickname тохируулах алхам руу
    session["phone_verified"] = True
    session["verified_phone"] = phone
    session["registration_pending"] = True
    return redirect(url_for("setup_nickname"))


# ============================================================
# ADMIN НУУЦ ҮГ — ADMIN_PASSWORD_HASH env (werkzeug hash) тохируулсан бол
# admin утас verify.mn-ийн оронд нууц үгээр нэвтэрнэ. Нууц үгийг өөрийг нь
# хаана ч хадгалахгүй. Шинэ hash-ийг /admin/password дээр үүсгэнэ.
# ============================================================
ADMIN_PASSWORD_MIN = 6
_pw_fails = {}   # ip -> (fail_count, locked_until)


def admin_password_hash():
    return (os.getenv("ADMIN_PASSWORD_HASH") or "").strip()


def admin_password_user(phone):
    """Admin утас бөгөөд ADMIN_PASSWORD_HASH тохируулсан бол user doc-ийг буцаана."""
    if not phone or phone not in admin_phones() or not admin_password_hash():
        return None
    return users_collection.find_one({"phone": phone})


@app.route("/auth/password", methods=["GET", "POST"])
def auth_password():
    phone = session.get("pw_phone")
    user = admin_password_user(phone)
    if not user:
        return redirect(url_for("login"))

    page = dict(phone=display_phone(phone), heading="Нууц үг", label="Нууц үг",
                action=url_for("auth_password"))
    if request.method == "GET":
        return render_template("pin.html", **page)

    ip = _pin_client_ip()
    fails, locked_until = _pw_fails.get(ip, (0, 0))
    if locked_until > time.time():
        mins = int((locked_until - time.time()) // 60) + 1
        return render_template("pin.html", **page,
                               error=f"Олон удаа буруу оруулсан. {mins} минутын дараа дахин оролдоно уу.")

    try:
        ok = check_password_hash(admin_password_hash(), request.form.get("pin") or "")
    except Exception:
        ok = False   # env-ийн hash формат буруу
    if not ok:
        fails += 1
        _pw_fails[ip] = (0, time.time() + PIN_LOCK_SECONDS) if fails >= PIN_MAX_FAILS else (fails, 0)
        print(f"⚠️ Admin password буруу: phone={phone} ip={ip}")
        return render_template("pin.html", **page, error="Нууц үг буруу байна.")

    _pw_fails.pop(ip, None)
    session.clear()
    session.permanent = True
    session["user_id"] = str(user["_id"])
    session["user_name"] = user.get("nickname", "Anonymous")
    session["phone"] = phone
    session["authenticated"] = True
    session["login_at"] = time.time()
    users_collection.update_one({"_id": user["_id"]}, {"$set": {"last_login_at": utcnow()}})
    return redirect(url_for("dashboard"))


# ============================================================
# ХЭРЭГЛЭГЧИЙН PIN — admin /admin/users дээрээс тохируулна. users.login_pin_hash
# байвал verify.mn-ийг алгасаад PIN-ээр нэвтэрнэ. PIN-ийг өөрийг нь хадгалахгүй.
# ============================================================
USER_PIN_MIN = 4
USER_PIN_MAX = 32
_upin_fails = {}   # "ip" / "phone" -> (fail_count, locked_until)


def _upin_locked(*keys):
    now = time.time()
    return max((_upin_fails.get(k, (0, 0))[1] for k in keys), default=0) - now


def _upin_fail(*keys):
    for k in keys:
        fails, _ = _upin_fails.get(k, (0, 0))
        fails += 1
        _upin_fails[k] = (0, time.time() + PIN_LOCK_SECONDS) if fails >= PIN_MAX_FAILS else (fails, 0)


@app.route("/auth/user-pin", methods=["GET", "POST"])
def auth_user_pin():
    phone = session.get("upin_phone")
    user = users_collection.find_one({"phone": phone, "login_pin_hash": {"$exists": True}}) if phone else None
    if not user:
        return redirect(url_for("login"))

    page = dict(phone=display_phone(phone), action=url_for("auth_user_pin"))
    if request.method == "GET":
        return render_template("pin.html", **page)

    # IP болон утсаар хоёуланг нь түгжинэ (олон IP-ээс таах оролдлогоос сэргийлнэ)
    ip_key, phone_key = f"ip:{_pin_client_ip()}", f"phone:{phone}"
    left = _upin_locked(ip_key, phone_key)
    if left > 0:
        return render_template("pin.html", **page,
                               error=f"Олон удаа буруу оруулсан. {int(left // 60) + 1} минутын дараа дахин оролдоно уу.")

    try:
        ok = check_password_hash(user["login_pin_hash"], request.form.get("pin") or "")
    except Exception:
        ok = False
    if not ok:
        _upin_fail(ip_key, phone_key)
        print(f"⚠️ User PIN буруу: phone={phone} ip={ip_key[3:]}")
        return render_template("pin.html", **page, error="PIN код буруу байна.")

    _upin_fails.pop(ip_key, None)
    _upin_fails.pop(phone_key, None)
    _start_user_session(user)
    return redirect(url_for("home"))


def _start_user_session(user):
    """PIN-ээр (утас эсвэл email) нэвтэрсэн хэрэглэгчийн session-ийг шинээр үүсгэнэ."""
    session.clear()
    session.permanent = True
    session["user_id"] = str(user["_id"])
    session["user_name"] = user.get("nickname", "Anonymous")
    session["phone"] = user.get("phone")
    session["authenticated"] = True
    session["login_at"] = time.time()
    users_collection.update_one({"_id": user["_id"]}, {"$set": {"last_login_at": utcnow()}})


@app.post("/api/admin/users/<user_id>/pin")
@admin_required
def admin_user_set_pin(user_id):
    if not ObjectId.is_valid(user_id):
        return jsonify({"ok": False, "message": "User ID буруу байна."}), 400
    pin = str((request.get_json(silent=True) or {}).get("pin") or "")
    if not USER_PIN_MIN <= len(pin) <= USER_PIN_MAX:
        return jsonify({"ok": False,
                        "message": f"PIN {USER_PIN_MIN}-{USER_PIN_MAX} тэмдэгт байна."}), 400
    result = users_collection.update_one(
        {"_id": ObjectId(user_id)},
        {"$set": {"login_pin_hash": generate_password_hash(pin), "login_pin_set_at": utcnow()}},
    )
    if not result.matched_count:
        return jsonify({"ok": False, "message": "Хэрэглэгч олдсонгүй."}), 404
    return jsonify({"ok": True})


@app.post("/api/admin/users")
@admin_required
def admin_user_create():
    """Admin шинэ хэрэглэгч үүсгэнэ — зөвхөн PIN-тэй (verify.mn-гүй нэвтэрнэ)."""
    data = request.get_json(silent=True) or {}
    phone = normalize_phone(data.get("phone"))
    nickname = str(data.get("nickname") or "").strip()
    pin = str(data.get("pin") or "")

    if not phone:
        return jsonify({"ok": False, "message": "Утасны дугаар буруу байна."}), 400
    if not 3 <= len(nickname) <= 30:
        return jsonify({"ok": False, "message": "Nickname 3-30 тэмдэгт байна."}), 400
    if not USER_PIN_MIN <= len(pin) <= USER_PIN_MAX:
        return jsonify({"ok": False, "message": f"PIN {USER_PIN_MIN}-{USER_PIN_MAX} тэмдэгт байна."}), 400
    if users_collection.find_one({"phone": phone}, {"_id": 1}):
        return jsonify({"ok": False, "message": "Энэ утсаар хэрэглэгч аль хэдийн байна."}), 409
    if users_collection.find_one(
        {"nickname": {"$regex": f"^{re.escape(nickname)}$", "$options": "i"}}, {"_id": 1}
    ):
        return jsonify({"ok": False, "message": "Энэ nickname аль хэдийн ашиглагдаж байна."}), 409

    now = utcnow()
    try:
        result = users_collection.insert_one({
            "phone": phone,
            "nickname": nickname,
            "created_at": now,
            "is_active": True,
            "auth_method": "pin",
            "login_pin_hash": generate_password_hash(pin),
            "login_pin_set_at": now,
            "created_by_admin": str(session.get("user_id") or ""),
        })
    except DuplicateKeyError:
        return jsonify({"ok": False, "message": "Энэ утсаар хэрэглэгч аль хэдийн байна."}), 409
    return jsonify({"ok": True, "id": str(result.inserted_id)})


@app.delete("/api/admin/users/<user_id>/pin")
@admin_required
def admin_user_delete_pin(user_id):
    if not ObjectId.is_valid(user_id):
        return jsonify({"ok": False, "message": "User ID буруу байна."}), 400
    result = users_collection.update_one(
        {"_id": ObjectId(user_id)},
        {"$unset": {"login_pin_hash": "", "login_pin_set_at": ""}},
    )
    if not result.matched_count:
        return jsonify({"ok": False, "message": "Хэрэглэгч олдсонгүй."}), 404
    return jsonify({"ok": True})


@app.route("/admin/password", methods=["GET", "POST"])
@admin_required
def admin_password_page():
    """Шинэ нууц үгийн hash үүсгэнэ — admin түүнийг ADMIN_PASSWORD_HASH env-д тавина."""
    user = current_user()
    current_hash = admin_password_hash()
    ctx = dict(has_password=bool(current_hash), phone=display_phone(user.get("phone")))

    if request.method == "GET":
        return render_template("admin_password.html", **ctx)

    current = request.form.get("current_password") or ""
    new = request.form.get("new_password") or ""
    confirm = request.form.get("confirm_password") or ""

    if current_hash:
        try:
            ok = check_password_hash(current_hash, current)
        except Exception:
            ok = False
        if not ok:
            return render_template("admin_password.html", **ctx, error="Одоогийн нууц үг буруу байна.")
    if len(new) < ADMIN_PASSWORD_MIN:
        return render_template("admin_password.html", **ctx,
                               error=f"Нууц үг хамгийн багадаа {ADMIN_PASSWORD_MIN} тэмдэгт байна.")
    if new != confirm:
        return render_template("admin_password.html", **ctx, error="Шинэ нууц үг таарахгүй байна.")

    return render_template("admin_password.html", **ctx, new_hash=generate_password_hash(new))


@app.route(
    "/auth/start",
    methods=["POST"],
)
def auth_start():

    raw_phone = request.form.get("phone")

    phone = normalize_phone(raw_phone)

    if not phone:
        return render_template(
            "login.html",
            error="Утасны дугаар буруу байна.",
            phone=raw_phone,
            tab="phone",
        )

    # Тест эрх: verify.mn-ийн оронд PIN код асууна
    if is_test_login_phone(phone):
        session["pin_phone"] = phone
        return redirect(url_for("auth_pin"))

    # Admin нууц үг тохируулсан бол verify.mn-ийн оронд нууц үг асууна
    if admin_password_user(phone):
        session["pw_phone"] = phone
        return redirect(url_for("auth_password"))

    # Admin-аас PIN тохируулсан хэрэглэгч verify.mn-гүйгээр PIN-ээр нэвтэрнэ
    if users_collection.find_one({"phone": phone, "login_pin_hash": {"$exists": True}}, {"_id": 1}):
        session["upin_phone"] = phone
        return redirect(url_for("auth_user_pin"))

    # Admin утсаар (verify.mn) нэвтрэхийг хаасан бол email рүү чиглүүлнэ
    if not phone_verify_enabled():
        return render_template(
            "login.html",
            error="Утсаар баталгаажуулж нэвтрэх түр хаалттай байна. Email-ээр нэвтэрнэ үү.",
            tab="email",
        )

    # +97685963616 -> 85963616
    verify_phone = phone[4:]
    print("🐍 File: render_server/app.py | Line: 352 | auth_start ~ verify_phone",verify_phone)

    try:

        # ====================================================
        # VERIFY.MN CREATE SESSION
        # ====================================================

        result = verify_create_session(
            verify_phone,
            None,
            verify_url,
            api_key_verify,
        )


    except Exception as e:

        print(
            "VERIFY CREATE ERROR:",
            e,
        )

        return render_template(
            "login.html",
            error="Баталгаажуулах хүсэлт үүсгэж чадсангүй.",
            phone=phone,
            tab="phone",
        )

    if not isinstance(result, dict):

        return render_template(
            "login.html",
            error="VERIFY.MN буруу хариу буцаалаа.",
            phone=phone,
            tab="phone",
        )

    verify_session_id = result.get(
        "sessionId"
    )
    if not verify_session_id:

        return render_template(
            "login.html",
            error=(
                result.get("message")
                or
                "Session ID олдсонгүй."
            ),
            phone=phone,
            tab="phone",
        )

    # Browser-д VERIFY sessionId өгөхгүй.
    pending_id = str(
        uuid.uuid4()
    )

    expires_at = parse_iso_datetime(
        result.get("expiresAt")
    )

    if not expires_at:

        # API expiry өгөөгүй тохиолдолд
        # production дээр өөр timeout тавьж болно.
        expires_at = utcnow()

    pending_auth_collection.insert_one(
        {
            "_id": pending_id,

            "phone": phone,

            # VERIFY.MN-ийн session id
            "verify_session_id": verify_session_id,

            "shortcode": result.get(
                "shortcode"
            ),

            "text": result.get(
                "text"
            ),

            "sms_uri": result.get(
                "smsUri"
            ),

            "display_instruction": result.get(
                "displayInstruction"
            ),

            "expires_at": expires_at,

            "created_at": utcnow(),

            "status": "PENDING",

            "last_verify_status": None,
        }
    )

    return redirect(
        url_for(
            "verify_page",
            pending_id=pending_id,
        )
    )

@app.route(
    "/auth/verify/<pending_id>"
)
def verify_page(pending_id):

    pending = pending_auth_collection.find_one(
        {
            "_id": pending_id,
        }
    )

    if not pending:

        return redirect(
            url_for("login")
        )

    if pending.get("status") == "VERIFIED":

        if get_current_user():

            return redirect(
                url_for("home")
            )

    expires_at = pending.get(
        "expires_at"
    )

    if (
        expires_at
        and
        expires_at <= utcnow()
    ):

        pending_auth_collection.update_one(
            {
                "_id": pending_id,
            },
            {
                "$set": {
                    "status": "EXPIRED",
                }
            },
        )

        return render_template(
            "login.html",
            error=(
                "Баталгаажуулах хугацаа дууссан. "
                "Дахин оролдоно уу."
            ),
            tab="phone",
        )

    return render_template(
        "verify.html",

        pending_id=pending_id,

        phone=pending.get(
            "phone"
        ),

        shortcode=pending.get(
            "shortcode"
        ),

        text=pending.get(
            "text"
        ),

        sms_uri=pending.get(
            "sms_uri"
        ),

        display_instruction=pending.get(
            "display_instruction"
        ),

        expires_at=(
            expires_at.isoformat()
            if expires_at
            else ""
        ),
    )


# ============================================================
# CHECK VERIFY STATUS
# ============================================================

@app.route(
    "/auth/status/<pending_id>",
    methods=["GET"],
)
def auth_status(pending_id):

    pending = pending_auth_collection.find_one(
        {
            "_id": pending_id,
        }
    )

    if not pending:

        return jsonify(
            {
                "success": False,
                "status": "NOT_FOUND",
                "message": "Login хүсэлт олдсонгүй.",
            }
        ), 404

    if pending.get("status") == "EXPIRED":

        return jsonify(
            {
                "success": False,
                "status": "EXPIRED",
            }
        )

    expires_at = pending.get(
        "expires_at"
    )

    if (
        expires_at
        and
        expires_at <= utcnow()
    ):

        pending_auth_collection.update_one(
            {
                "_id": pending_id,
            },
            {
                "$set": {
                    "status": "EXPIRED",
                }
            },
        )

        return jsonify(
            {
                "success": False,
                "status": "EXPIRED",
                "message": "Хугацаа дууссан.",
            }
        )

    verify_session_id = pending.get(
        "verify_session_id"
    )
    #print("🐍 File: render_server/app.py | Line: 621 | auth_status ~ verify_session_id",verify_session_id)

    if not verify_session_id:

        return jsonify(
            {
                "success": False,
                "status": "INVALID",
            }
        ), 400

    try:
        # Admin дугаарт verify.mn-ийг алгасдаг байсан bypass-ыг устгасан —
        # admin нь /admin/password-оор тохируулсан нууц үгээр нэвтэрнэ.
        result = verify_msg_log(
            verify_session_id,
            verify_url,
        )

        print(
            "VERIFY STATUS >>>>>>>>>>>>>>",
            result,
        )

    except Exception as e:

        print(
            "VERIFY STATUS ERROR:",
            e,
        )

        return jsonify(
            {
                "success": False,
                "status": "ERROR",
                "message": "VERIFY.MN шалгалт амжилтгүй.",
            }
        ), 500

    if not isinstance(result, dict):

        return jsonify(
            {
                "success": False,
                "status": "ERROR",
            }
        )

    verify_status = result.get(
        "sessionStatus"
    )

    pending_auth_collection.update_one(
        {
            "_id": pending_id,
        },
        {
            "$set": {
                "last_verify_status": verify_status,
                "last_checked_at": utcnow(),
            }
        },
    )

    # ========================================================
    # NOT VERIFIED YET
    # ========================================================

    if verify_status != "VERIFIED":

        return jsonify(
            {
                "success": False,
                "verified": False,
                "status": (
                    verify_status
                    or
                    "PENDING"
                ),
            }
        )

    # ========================================================
    # ATOMIC CONSUME
    # ========================================================
    #
    # Нэг VERIFY session-ээр олон browser login хийхээс хамгаална.
    # ========================================================

    consumed = pending_auth_collection.find_one_and_update(
        {
            "_id": pending_id,
            "status": "PENDING",
        },
        {
            "$set": {
                "status": "VERIFIED",
                "verified_at": utcnow(),
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    

    if not consumed:

        return jsonify(
            {
                "success": False,
                "status": "ALREADY_USED",
            }
        ), 409

    phone = consumed.get(
        "phone"
    )

    # phone хоосон бол {"phone": None} нь утасгүй (email) хэрэглэгчийг олчихно
    if not phone:
        return jsonify({"success": False, "status": "INVALID"}), 400

    now = utcnow()

    # ========================================================
    # CREATE / UPDATE USER
    # ========================================================

    user = users_collection.find_one(
        {
            "phone": phone,
        }
    )
    # ========================================================
    # FLASK LOGIN SESSION
    # ========================================================
    if user:
        session.clear()

        session.permanent = True

        session["user_id"] = str(
            user["_id"]
        )
        session["user_name"] = user.get('nickname','Anonymous')
        session["phone"] = phone

        session["authenticated"] = True

        users_collection.update_one(
            {
                "_id": user["_id"],
            },
            {
                "$set": {
                    "last_login_at": utcnow(),
                }
            },
        )
        return jsonify(
            {
                "success": True,
                "verified": True,
                "status": "VERIFIED",
                "redirect": url_for("home"),
            }
        )
    # ========================================================
    # 2. ШИНЭ ХЭРЭГЛЭГЧ
    # ========================================================
    #
    # ОДООХОНДОО users collection-д үүсгэхгүй.
    # VERIFY болсон утсыг session-д түр хадгална.
    # ========================================================

    session.clear()

    session["phone_verified"] = True
    session["verified_phone"] = phone
    session["registration_pending"] = True

    return jsonify(
        {
            "success": True,
            "verified": True,
            "status": "VERIFIED",
            "is_new_user": True,
            "redirect": url_for(
                "setup_nickname"
            ),
        }
    )


@app.route(
    "/setup-nickname",
    methods=["GET", "POST"],
)
def setup_nickname():

    # =====================================================
    # ЗӨВХӨН VERIFY ХИЙСЭН ШИНЭ USER ОРОХ ЭРХТЭЙ
    # =====================================================

    if not session.get("phone_verified"):

        return redirect(
            url_for("login")
        )

    if not session.get("registration_pending"):

        return redirect(
            url_for("login")
        )


    phone = session.get(
        "verified_phone"
    )

    if not phone:

        session.clear()

        return redirect(
            url_for("login")
        )


    # =====================================================
    # ДАХИН ШАЛГАНА
    # =====================================================

    existing_user = users_collection.find_one(
        {
            "phone": phone,
        }
    )

    if existing_user:

        # Хэрэв зэрэгцээ request-ээр user аль хэдийн үүссэн бол
        # шууд login болгоно.

        session.clear()

        session.permanent = True

        session["user_id"] = str(
            existing_user["_id"]
        )

        session["phone"] = phone

        session["nickname"] = existing_user.get(
            "nickname"
        )

        session["authenticated"] = True

        return redirect(
            url_for("home")
        )


    # =====================================================
    # GET
    # =====================================================

    if request.method == "GET":

        return render_template(
            "setup_nickname.html",
            phone=phone,
        )


    # =====================================================
    # POST
    # =====================================================

    nickname = str(
        request.form.get("nickname")
        or ""
    ).strip()


    # =====================================================
    # VALIDATION
    # =====================================================

    if len(nickname) < 3:

        return render_template(
            "setup_nickname.html",
            phone=phone,
            nickname=nickname,
            error="Nickname хамгийн багадаа 3 тэмдэгт байна.",
        )


    if len(nickname) > 30:

        return render_template(
            "setup_nickname.html",
            phone=phone,
            nickname=nickname,
            error="Nickname хамгийн ихдээ 30 тэмдэгт байна.",
        )


    # =====================================================
    # NICKNAME ДАВХАРДСАН ЭСЭХ
    # =====================================================

    import re

    nickname_exists = users_collection.find_one(
        {
            "nickname": {
                "$regex": (
                    "^"
                    + re.escape(nickname)
                    + "$"
                ),
                "$options": "i",
            }
        }
    )

    if nickname_exists:

        return render_template(
            "setup_nickname.html",
            phone=phone,
            nickname=nickname,
            error="Энэ nickname аль хэдийн ашиглагдаж байна.",
        )


    # =====================================================
    # USER CREATE
    # =====================================================

    now = utcnow()

    new_user = {
        "phone": phone,
        "nickname": nickname,

        # Password шаардлагагүй.
        # password_hash field үүсгэхгүй.

        "created_at": now,
        "last_login_at": now,

        "is_active": True,

        "auth_method": "phone",
    }


    result = users_collection.insert_one(
        new_user
    )


    # =====================================================
    # LOGIN SESSION
    # =====================================================

    session.clear()

    session.permanent = True

    session["user_id"] = str(
        result.inserted_id
    )

    session["phone"] = phone

    session["nickname"] = nickname

    session["authenticated"] = True

    session["authenticated_at"] = (
        now.isoformat()
    )


    return redirect(
        url_for("home")
    )

def _get_json():
    # sendBeacon нь text/plain илгээдэг тул force=True
    return request.get_json(force=True, silent=True) or {}

@app.get("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

@app.route("/playback/ping", methods=["POST"])
def playback_ping():
    user = get_current_user()
    if not user:
        return "", 401

    d = _get_json()
    now = time.time()
    ct = float(d.get("ct") or 0)

    doc = users_collection.find_one_and_update(
        {"_id": user["_id"], "playback.token": d.get("t")},
        {"$set": {
            "playback.last_seen": now,
            "playback.pos": ct,
            "playback.pos_at": now,
            "playback.paused": bool(d.get("p", True)),
        }},
        projection={"playback": 1},
        return_document=ReturnDocument.AFTER,
    )

    if not doc:
        return "", 409          # өөр tab / хүчингүй token

    pb = doc.get("playback") or {}
    video_id = pb.get("video_id")       # <-- token үүсгэх үед хадгалсан талбарын нэр
    anime_id = pb.get("anime_id")

    if video_id and ct > 0:
        try:
            save_progress(user["_id"], video_id, anime_id, ct, d.get("d"))
        except Exception as e:
            print("[progress] save failed:", e)    # ping-ийг унагаахгүй

    return "", 204
@app.route("/playback/end", methods=["POST"])
def playback_end():
    user = get_current_user()
    if not user:
        return "", 204
    users_collection.update_one(
        {"_id": user["_id"], "playback.token": _get_json().get("t")},
        {"$unset": {"playback": ""}}
    )
    return "", 204
@app.post("/api/favorites/toggle")
def api_favorite_toggle():
    user = get_current_user()
    if not user:
        return jsonify({"error": "unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    anime_id = str(data.get("anime_id") or "").strip()
    if not anime_id:
        return jsonify({"error": "anime_id required"}), 400

    return jsonify({"favorite": toggle_favorite(user["_id"], anime_id)})
def save_watch_history(user, video):
    anime_id = video.get("anime_id")
    print("🐍 File: render_server/app.py | Line: 1716 | save_watch_history ~ anime_id",anime_id)
    if not anime_id:
        return
    anime = anime_collection.find_one({
            "_id": ObjectId(video.get("anime_id"))
        })

    upsert_watch_history(
        user_id=user["_id"],
        anime_id=anime_id,
        anime_name=anime['name'],
        video_id=video["_id"],
        name=video.get("title"),
    )
    '''
    watch_history_collection.update_one(
        {"user_id": user["_id"], "anime_id": anime_id},
        {
            "$set": {
                "video_id": video["_id"],
                "watched_at": time.time(),
                "name" : video["title"]
            },
            "$setOnInsert": {
                "created_at": datetime.now(timezone.utc),
            },
        },
        upsert=True,
    )
    '''
    print("🐍 File: render_server/app.py | Line: 1734 | save_watch_history ~ datetime.now(timezone.utc)",datetime.now(timezone.utc))

@app.get("/user_watches")
@admin_required            # <-- өөрийн админ decorator / шалгалт
def user_watches():
    page = request.args.get("page", 1, type=int)
    uid = request.args.get("user_id") or None
    q = (request.args.get("q") or "").strip() or None
    per_page = 50

    total, rows = list_all_watches(page, per_page, uid, q)

    # Хэрэглэгчийн нэрийг Mongo-оос нэг дор авах
    ids = list({r["user_id"] for r in rows})
    users = {}
    if ids:
        for u in users_collection.find(
            {"_id": {"$in": [_to_query_id(i) for i in ids]}},
            {"nickname": 1, "phone": 1},
        ):
            users[str(u["_id"])] = u

    for r in rows:
        u = users.get(r["user_id"], {})
        r["nickname"] = u.get("nickname") or "—"
        r["phone"] = u.get("phone") or ""
        r["watched_at"] = r["watched_at"] + timedelta(hours=8)   # Улаанбаатар

    pages = max(1, (total + per_page - 1) // per_page)
    return render_template("user_watches.html", rows=rows, total=total,
                           page=page, pages=pages, q=q or "", uid=uid or "")


def _video_lookup(video_ids):
    """video_id (str) → {title, episode_number, anime_id}"""
    oids = [ObjectId(v) for v in video_ids if ObjectId.is_valid(v)]
    out = {}
    if oids:
        for v in videos_collection.find(
            {"_id": {"$in": oids}},
            {"title": 1, "episode_number": 1, "anime_id": 1},
        ):
            out[str(v["_id"])] = v
    return out


def _anime_lookup(anime_ids):
    """anime_id (str) → anime doc (name, name_mn, image_url)"""
    oids = [ObjectId(a) for a in anime_ids if a and ObjectId.is_valid(str(a))]
    out = {}
    if oids:
        for a in anime_collection.find(
            {"_id": {"$in": oids}},
            {"name": 1, "name_mn": 1, "image_url": 1},
        ):
            out[str(a["_id"])] = a
    return out


@app.get("/admin/comments")
@admin_required
def admin_comments():
    page = request.args.get("page", 1, type=int)
    order = "asc" if request.args.get("order") == "asc" else "desc"
    q = (request.args.get("q") or "").strip() or None
    uid = (request.args.get("user_id") or "").strip() or None
    per_page = 50

    total, rows = list_all_comments(page, per_page, order, q, uid)

    users = {}
    user_ids = list({r["user_id"] for r in rows})
    if user_ids:
        for u in users_collection.find(
            {"_id": {"$in": [_to_query_id(i) for i in user_ids]}},
            {"nickname": 1, "phone": 1},
        ):
            users[str(u["_id"])] = u

    videos = _video_lookup({r["video_id"] for r in rows})
    animes = _anime_lookup({str(v.get("anime_id") or "") for v in videos.values()})

    for r in rows:
        u = users.get(r["user_id"], {})
        r["nickname"] = u.get("nickname") or "—"
        r["phone"] = u.get("phone") or ""
        v = videos.get(r["video_id"], {})
        a = animes.get(str(v.get("anime_id") or ""), {})
        r["video_title"] = v.get("title") or "—"
        r["episode_number"] = v.get("episode_number")
        r["anime_name"] = a.get("name_mn") or a.get("name") or ""
        r["created_at"] = r["created_at"] + timedelta(hours=8)   # Улаанбаатар

    pages = max(1, (total + per_page - 1) // per_page)
    return render_template("admin_comments.html", rows=rows, total=total, page=page,
                           pages=pages, order=order, q=q or "", uid=uid or "")


@app.get("/admin/purchases")
@admin_required
def admin_purchases():
    page = request.args.get("page", 1, type=int)
    status = (request.args.get("status") or "").strip()
    uid = (request.args.get("user_id") or "").strip()
    per_page = 50

    query = {}
    if status in ("paid", "pending", "cancelled"):
        query["status"] = status
    elif status:
        query["status"] = {"$nin": ["paid", "pending", "cancelled"]}
    if uid:
        # user_id зарим бичлэгт str, заримд ObjectId
        query["user_id"] = {"$in": list({uid, _to_query_id(uid)})}

    total = purchases_collection.count_documents(query)
    pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(page, pages))
    rows = list(
        purchases_collection.find(query)
        .sort([("created_at", -1), ("_id", -1)])
        .skip((page - 1) * per_page)
        .limit(per_page)
    )

    # Нийт орлого (шүүлтээс үл хамааран paid)
    agg = list(purchases_collection.aggregate([
        {"$match": {"status": "paid"}},
        {"$group": {"_id": None, "sum": {"$sum": "$amount"}, "n": {"$sum": 1}}},
    ]))
    paid_sum = agg[0]["sum"] if agg else 0
    paid_count = agg[0]["n"] if agg else 0

    users = {}
    user_ids = list({str(r.get("user_id")) for r in rows if r.get("user_id")})
    if user_ids:
        for u in users_collection.find(
            {"_id": {"$in": [_to_query_id(i) for i in user_ids]}},
            {"nickname": 1, "phone": 1},
        ):
            users[str(u["_id"])] = u

    videos = _video_lookup({str(r.get("video_id")) for r in rows if r.get("video_id")})
    animes = _anime_lookup({str(v.get("anime_id") or "") for v in videos.values()})

    for r in rows:
        r["user_id"] = str(r.get("user_id") or "")
        r["video_id"] = str(r.get("video_id") or "")
        u = users.get(r["user_id"], {})
        r["nickname"] = u.get("nickname") or "—"
        r["phone"] = u.get("phone") or ""
        v = videos.get(r["video_id"], {})
        a = animes.get(str(v.get("anime_id") or ""), {})
        r["video_title"] = v.get("title") or "—"
        r["episode_number"] = v.get("episode_number")
        r["anime_name"] = a.get("name_mn") or a.get("name") or ""
        if r.get("kind") == "plan":
            plan = PLANS.get(r.get("plan"), {})
            r["anime_name"] = "💎 Сарын багц"
            r["video_title"] = f"{plan.get('name') or r.get('plan')} багц ({PLAN_DAYS} хоног)"
        ca = r.get("created_at")
        r["created_at"] = ca + timedelta(hours=8) if isinstance(ca, datetime) else None  # Улаанбаатар

    return render_template("admin_purchases.html", rows=rows, total=total, page=page,
                           pages=pages, status=status, uid=uid,
                           paid_sum=paid_sum, paid_count=paid_count)


# =====================================================================
# REPORT — хэрэглэгч ангийн алдааг мэдээлэх
# =====================================================================
# Хадгалалт: MySQL video_reports (utils.py — add_report, list_reports, ...)
REPORT_TYPES = {
    "no_video": "Бичлэг гарахгүй байна",
    "no_sub": "Хадмал (саб) гарахгүй / буруу",
    "no_audio": "Дуу гарахгүй байна",
    "buffering": "Гацаж / удаан ачаалж байна",
    "wrong_episode": "Буруу анги / дараалал буруу",
    "quality": "Чанар муу",
    "other": "Бусад",
}
REPORT_DAILY_LIMIT = 20


@app.post("/api/report")
@login_required
def report_create():
    user = current_user()
    data = request.get_json(silent=True) or {}
    video_id = str(data.get("video_id") or "")
    rtype = str(data.get("type") or "")
    note = str(data.get("note") or "").strip()[:500]

    if rtype not in REPORT_TYPES:
        return jsonify({"ok": False, "error": "Төрлөө сонгоно уу."}), 400
    if rtype == "other" and not note:
        return jsonify({"ok": False, "error": "Юу болсныг товч бичнэ үү."}), 400
    if not ObjectId.is_valid(video_id):
        return jsonify({"ok": False, "error": "Анги олдсонгүй."}), 404
    video = videos_collection.find_one({"_id": ObjectId(video_id)},
                                       {"title": 1, "episode_number": 1, "anime_id": 1})
    if not video:
        return jsonify({"ok": False, "error": "Анги олдсонгүй."}), 404

    uid = str(user["_id"])
    anime = None
    if video.get("anime_id"):
        anime = anime_collection.find_one({"_id": _to_query_id(str(video["anime_id"]))},
                                          {"name": 1, "name_mn": 1})
    try:
        position = round(float(data.get("position") or 0), 1)
    except (TypeError, ValueError):
        position = 0

    try:
        # Нэг ангид нэг төрлийн мэдээллийг 10 минутад нэг л удаа
        if report_recent_exists(uid, video_id, rtype, minutes=10):
            return jsonify({"ok": True, "duplicate": True})
        if report_count_since(uid, hours=24) >= REPORT_DAILY_LIMIT:
            return jsonify({"ok": False, "error": "Өнөөдөр хэт олон мэдээлэл илгээсэн байна."}), 429

        add_report(
            user_id=uid,
            video_id=video_id,
            anime_id=str(video.get("anime_id") or ""),
            # Анги/анимэ устсан ч түүх уншигдахаар нэрийг хадгална
            anime_name=(anime or {}).get("name_mn") or (anime or {}).get("name") or "",
            episode_number=video.get("episode_number"),
            video_title=video.get("title") or "",
            rtype=rtype,
            note=note,
            position_sec=position,
            ua=request.headers.get("User-Agent", ""),
        )
    except Exception as e:
        print("❌ [REPORT] save failed:", repr(e))
        return jsonify({"ok": False, "error": "Хадгалахад алдаа гарлаа. Дахин оролдоно уу."}), 500
    return jsonify({"ok": True})


@app.get("/admin/reports")
@admin_required
def admin_reports():
    page = request.args.get("page", 1, type=int)
    status = (request.args.get("status") or "open").strip()
    rtype = (request.args.get("type") or "").strip()
    per_page = 50

    if rtype not in REPORT_TYPES:
        rtype = ""
    st = status if status in ("open", "resolved") else None

    total, _ = list_reports(page=1, per_page=1, status=st, rtype=rtype or None)
    pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(page, pages))
    _, rows = list_reports(page=page, per_page=per_page, status=st, rtype=rtype or None)

    by_type = report_open_counts()
    open_count = sum(by_type.values())

    users = {}
    user_ids = list({r.get("user_id") for r in rows if r.get("user_id")})
    if user_ids:
        for u in users_collection.find({"_id": {"$in": [_to_query_id(i) for i in user_ids]}},
                                       {"nickname": 1, "phone": 1}):
            users[str(u["_id"])] = u

    for r in rows:
        r["id"] = str(r["id"])
        u = users.get(r.get("user_id") or "", {})
        r["nickname"] = u.get("nickname") or "—"
        r["phone"] = u.get("phone") or ""
        r["type_label"] = REPORT_TYPES.get(r.get("type"), r.get("type") or "—")
        ca = r.get("created_at")
        r["created_at"] = ca + timedelta(hours=8) if isinstance(ca, datetime) else None  # Улаанбаатар
        pos = int(r.get("position_sec") or 0)
        r["position_text"] = f"{pos // 60}:{pos % 60:02d}" if pos else ""

    return render_template("admin_reports.html", rows=rows, total=total, page=page, pages=pages,
                           status=status, rtype=rtype, types=REPORT_TYPES,
                           open_count=open_count, by_type=by_type)


@app.post("/api/admin/reports/<int:report_id>/status")
@admin_required
def admin_report_status(report_id):
    status = (request.get_json(silent=True) or {}).get("status")
    if status not in ("open", "resolved"):
        return jsonify({"ok": False, "error": "Буруу төлөв"}), 400
    ok = set_report_status(report_id, status)
    return jsonify({"ok": ok}), (200 if ok else 404)


@app.get("/admin/genres")
@admin_required
def admin_genres():
    # genre_ids нь ObjectId эсвэл str байж болох тул string болгож тоолно
    counts = {
        row["_id"]: row["n"]
        for row in anime_collection.aggregate([
            {"$unwind": "$genre_ids"},
            {"$group": {"_id": {"$toString": "$genre_ids"}, "n": {"$sum": 1}}},
        ])
    }
    genres = [
        {"id": str(g["_id"]), "name": g.get("name", ""), "count": counts.get(str(g["_id"]), 0)}
        for g in genres_collection.find({}, {"name": 1}).sort("name", 1)
    ]
    return render_template("admin_genres.html", genres=genres)


def _genre_name_from_request():
    data = request.get_json(silent=True) or {}
    return str(data.get("name") or "").strip()[:60]


@app.post("/api/admin/genres")
@admin_required
def admin_genre_create():
    name = _genre_name_from_request()
    if not name:
        return jsonify({"ok": False, "error": "Genre нэр оруулна уу."}), 400
    try:
        result = genres_collection.insert_one({"name": name, "created_at": utcnow()})
    except DuplicateKeyError:
        return jsonify({"ok": False, "error": "Энэ genre аль хэдийн байна."}), 409
    return jsonify({"ok": True, "id": str(result.inserted_id), "name": name})


@app.post("/api/admin/genres/<genre_id>/edit")
@admin_required
def admin_genre_edit(genre_id):
    if not ObjectId.is_valid(genre_id):
        return jsonify({"ok": False, "error": "Буруу ID"}), 400
    name = _genre_name_from_request()
    if not name:
        return jsonify({"ok": False, "error": "Genre нэр оруулна уу."}), 400
    try:
        result = genres_collection.update_one({"_id": ObjectId(genre_id)}, {"$set": {"name": name}})
    except DuplicateKeyError:
        return jsonify({"ok": False, "error": "Энэ нэртэй genre аль хэдийн байна."}), 409
    if not result.matched_count:
        return jsonify({"ok": False, "error": "Genre олдсонгүй."}), 404
    return jsonify({"ok": True, "name": name})


@app.post("/api/admin/genres/<genre_id>/delete")
@admin_required
def admin_genre_delete(genre_id):
    if not ObjectId.is_valid(genre_id):
        return jsonify({"ok": False, "error": "Буруу ID"}), 400
    oid = ObjectId(genre_id)
    result = genres_collection.delete_one({"_id": oid})
    if not result.deleted_count:
        return jsonify({"ok": False, "error": "Genre олдсонгүй."}), 404
    # Анимэнүүдээс энэ genre-ийг хасна (ObjectId болон str хэлбэрээр хоёуланг)
    pulled = anime_collection.update_many(
        {"genre_ids": {"$in": [oid, genre_id]}},
        {"$pull": {"genre_ids": {"$in": [oid, genre_id]}}},
    )
    return jsonify({"ok": True, "anime_updated": pulled.modified_count})


# ============================================================
# БАГЦ (bundles) — admin кино/анимэнүүдийг нэг багцад цуглуулна
# (жишээ: "Christopher Nolan-ий кинонууд"). active=True багцууд home
# хуудсанд тайлбартайгаа, урсдаг постерын мөр болж харагдана.
# Doc: {title, description, anime_ids: [ObjectId], active, sequence, created_at}
# ============================================================
def _bundle_anime(anime_ids, only_active=True):
    """anime_ids-ийн дарааллаар анимэ буцаана (устсан/идэвхгүйг алгасна)."""
    oids = [ObjectId(str(a)) for a in (anime_ids or []) if ObjectId.is_valid(str(a))]
    if not oids:
        return []
    query = {"_id": {"$in": oids}}
    if only_active:
        query["active"] = True
    found = {
        a["_id"]: a for a in anime_collection.find(
            query, {"name": 1, "name_mn": 1, "image_url": 1, "anime_type": 1, "active": 1,
                    "aired_from": 1})
    }
    out = []
    for oid in oids:
        a = found.get(oid)
        if a:
            out.append({
                "id": str(a["_id"]),
                "name": a.get("name") or "",
                "name_mn": a.get("name_mn") or "",
                "image_url": a.get("image_url") or "",
                "anime_type": a.get("anime_type") or "",
                "active": bool(a.get("active")),
                # Гарч эхэлсэн огноо — admin хуудсанд багцыг огноогоор эрэмбэлэхэд
                "aired_from": (a["aired_from"].strftime("%Y-%m-%d")
                               if isinstance(a.get("aired_from"), datetime) else ""),
            })
    return out


# "Сүүлд нэмэгдсэн ангиуд" хэсгийн тохиргоо — шинэ collection үүсгэхгүйн тулд
# bundles дотор тогтмол string _id-тай нэг doc болгож хадгална. Багцын бүх
# query-д BUNDLE_ONLY шүүлтүүрээр энэ doc-ийг алгасна.
LATEST_SETTINGS_ID = "latest_episodes"
LATEST_LAYOUTS = ("grid", "list")
LATEST_LIMIT_MIN, LATEST_LIMIT_MAX, LATEST_LIMIT_DEFAULT = 1, 50, 10
BUNDLE_ONLY = {"_id": {"$type": "objectId"}}


def get_latest_settings():
    doc = bundles_collection.find_one({"_id": LATEST_SETTINGS_ID}) or {}
    try:
        limit = int(doc.get("limit") or LATEST_LIMIT_DEFAULT)
    except (TypeError, ValueError):
        limit = LATEST_LIMIT_DEFAULT
    return {
        "enabled": doc.get("enabled", True),
        "limit": max(LATEST_LIMIT_MIN, min(LATEST_LIMIT_MAX, limit)),
        "layout": doc.get("layout") if doc.get("layout") in LATEST_LAYOUTS else "grid",
    }


@app.post("/api/admin/latest-settings")
@admin_required
def admin_latest_settings():
    data = request.get_json(silent=True) or {}
    try:
        limit = int(data.get("limit") or LATEST_LIMIT_DEFAULT)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Тоо буруу байна."}), 400
    if not LATEST_LIMIT_MIN <= limit <= LATEST_LIMIT_MAX:
        return jsonify({"ok": False,
                        "error": f"Тоо {LATEST_LIMIT_MIN}-{LATEST_LIMIT_MAX} хооронд байна."}), 400
    layout = data.get("layout")
    if layout not in LATEST_LAYOUTS:
        return jsonify({"ok": False, "error": "Буруу харагдац."}), 400
    bundles_collection.update_one(
        {"_id": LATEST_SETTINGS_ID},
        {"$set": {"enabled": bool(data.get("enabled")), "limit": limit, "layout": layout,
                  "updated_at": utcnow()}},
        upsert=True,
    )
    return jsonify({"ok": True})


# Утсаар (verify.mn) нэвтрэхийг admin асааж/унтраана. latest_episodes-тэй адил
# bundles дотор string _id-тай doc. Унтраасан үед зөвхөн verify.mn алхам хаагдана:
# тест PIN, admin нууц үг, admin-ийн тохируулсан утасны PIN, email PIN хэвээр.
AUTH_SETTINGS_ID = "auth_settings"


AUTH_SETTING_KEYS = ("phone_verify_enabled", "google_login_enabled")   # анхдагч: хоёулаа True


def _auth_settings():
    try:
        return bundles_collection.find_one({"_id": AUTH_SETTINGS_ID}) or {}
    except Exception as e:
        print("AUTH SETTINGS READ ERROR:", e)
        return {}   # DB алдаа гарвал анхдагч (нээлттэй)


def phone_verify_enabled():
    return _auth_settings().get("phone_verify_enabled", True)


def google_login_configured():
    return bool(os.getenv("GOOGLE_CLIENT_ID") and os.getenv("GOOGLE_CLIENT_SECRET"))


def google_login_available():
    """Env тохируулсан бөгөөд admin унтраагаагүй бол Google товч харагдана."""
    return google_login_configured() and _auth_settings().get("google_login_enabled", True)


@app.context_processor
def _inject_auth_settings():
    # Функцээр нь өгнө — template дуудсан үед л DB-ээс уншина
    return {"phone_verify_enabled": phone_verify_enabled,
            "google_login_available": google_login_available}


@app.post("/api/admin/auth-settings")
@admin_required
def admin_auth_settings():
    data = request.get_json(silent=True) or {}
    changes = {k: bool(data[k]) for k in AUTH_SETTING_KEYS if k in data}
    if not changes:
        return jsonify({"ok": False, "error": "Өөрчлөх тохиргоо алга."}), 400
    bundles_collection.update_one(
        {"_id": AUTH_SETTINGS_ID},
        {"$set": {**changes, "updated_at": utcnow()}},
        upsert=True,
    )
    print(f"🔧 Нэвтрэх тохиргоо: {changes}")
    return jsonify({"ok": True, **changes})


def get_active_bundles():
    bundles = []
    for b in bundles_collection.find({**BUNDLE_ONLY, "active": True}).sort([("sequence", 1), ("_id", -1)]):
        items = _bundle_anime(b.get("anime_ids"))
        if items:
            bundles.append({
                "id": str(b["_id"]),
                "title": b.get("title") or "",
                "description": b.get("description") or "",
                "items": items,
            })
    return bundles


def _bundle_fields_from_request():
    data = request.get_json(silent=True) or {}
    title = str(data.get("title") or "").strip()[:120]
    description = str(data.get("description") or "").strip()[:3000]
    try:
        sequence = int(data.get("sequence") or 0)
    except (TypeError, ValueError):
        sequence = 0
    return data, title, description, sequence


@app.get("/admin/bundles")
@admin_required
def admin_bundles():
    bundles = []
    for b in bundles_collection.find(BUNDLE_ONLY).sort([("sequence", 1), ("_id", -1)]):
        bundles.append({
            "id": str(b["_id"]),
            "title": b.get("title") or "",
            "description": b.get("description") or "",
            "active": bool(b.get("active")),
            "sequence": b.get("sequence") or 0,
            "items": _bundle_anime(b.get("anime_ids"), only_active=False),
        })
    return render_template("admin_bundles.html", bundles=bundles,
                           latest=get_latest_settings(),
                           latest_min=LATEST_LIMIT_MIN, latest_max=LATEST_LIMIT_MAX)


@app.get("/api/admin/bundles/search-anime")
@admin_required
def admin_bundle_search_anime():
    q = (request.args.get("q") or "").strip()[:60]
    query = {}
    if q:
        pattern = {"$regex": re.escape(q), "$options": "i"}
        query["$or"] = [{"name": pattern}, {"name_mn": pattern}]
    docs = anime_collection.find(
        query, {"name": 1, "name_mn": 1, "image_url": 1, "anime_type": 1, "active": 1}
    ).sort([("created_at", -1), ("_id", -1)]).limit(20)
    return jsonify({"ok": True, "items": [{
        "id": str(a["_id"]),
        "name": a.get("name") or "",
        "name_mn": a.get("name_mn") or "",
        "image_url": a.get("image_url") or "",
        "anime_type": a.get("anime_type") or "",
        "active": bool(a.get("active")),
    } for a in docs]})


@app.post("/api/admin/bundles")
@admin_required
def admin_bundle_create():
    _, title, description, sequence = _bundle_fields_from_request()
    if not title:
        return jsonify({"ok": False, "error": "Багцын нэр оруулна уу."}), 400
    result = bundles_collection.insert_one({
        "title": title, "description": description, "sequence": sequence,
        "anime_ids": [], "active": False, "created_at": utcnow(),
    })
    return jsonify({"ok": True, "id": str(result.inserted_id)})


@app.post("/api/admin/bundles/<bundle_id>/edit")
@admin_required
def admin_bundle_edit(bundle_id):
    if not ObjectId.is_valid(bundle_id):
        return jsonify({"ok": False, "error": "Буруу ID"}), 400
    data, title, description, sequence = _bundle_fields_from_request()
    if not title:
        return jsonify({"ok": False, "error": "Багцын нэр оруулна уу."}), 400
    update = {"title": title, "description": description, "sequence": sequence,
              "updated_at": utcnow()}
    if "anime_ids" in data:
        ids = []
        for a in data.get("anime_ids") or []:
            if ObjectId.is_valid(str(a)) and ObjectId(str(a)) not in ids:
                ids.append(ObjectId(str(a)))
        update["anime_ids"] = ids
    result = bundles_collection.update_one({"_id": ObjectId(bundle_id)}, {"$set": update})
    if not result.matched_count:
        return jsonify({"ok": False, "error": "Багц олдсонгүй."}), 404
    return jsonify({"ok": True})


@app.post("/api/admin/bundles/<bundle_id>/active")
@admin_required
def admin_bundle_active(bundle_id):
    if not ObjectId.is_valid(bundle_id):
        return jsonify({"ok": False, "error": "Буруу ID"}), 400
    active = bool((request.get_json(silent=True) or {}).get("active"))
    result = bundles_collection.update_one(
        {"_id": ObjectId(bundle_id)}, {"$set": {"active": active, "updated_at": utcnow()}})
    if not result.matched_count:
        return jsonify({"ok": False, "error": "Багц олдсонгүй."}), 404
    return jsonify({"ok": True, "active": active})


@app.post("/api/admin/bundles/<bundle_id>/delete")
@admin_required
def admin_bundle_delete(bundle_id):
    if not ObjectId.is_valid(bundle_id):
        return jsonify({"ok": False, "error": "Буруу ID"}), 400
    result = bundles_collection.delete_one({"_id": ObjectId(bundle_id)})
    if not result.deleted_count:
        return jsonify({"ok": False, "error": "Багц олдсонгүй."}), 404
    return jsonify({"ok": True})


@app.post("/api/admin/comments/<int:comment_id>/delete")
@admin_required
def admin_comment_delete(comment_id):
    if not soft_delete_comment(comment_id):
        return jsonify({"ok": False, "error": "Comment олдсонгүй."}), 404
    return jsonify({"ok": True})


@app.get("/admin/anime-ratings")
@admin_required
def admin_anime_ratings():
    sort = request.args.get("sort", "episode")
    if sort not in ("episode", "translation", "count", "name"):
        sort = "episode"

    stats = video_rating_stats()
    videos = _video_lookup({s["video_id"] for s in stats})

    per_anime = {}
    for s in stats:
        v = videos.get(s["video_id"])
        if not v or not v.get("anime_id"):
            continue
        aid = str(v["anime_id"])
        agg = per_anime.setdefault(aid, {
            "anime_id": aid, "ep_sum": 0, "ep_cnt": 0, "tr_sum": 0, "tr_cnt": 0,
            "videos": 0, "last_at": None,
        })
        agg["ep_sum"] += int(s["ep_sum"] or 0)
        agg["ep_cnt"] += int(s["ep_cnt"] or 0)
        agg["tr_sum"] += int(s["tr_sum"] or 0)
        agg["tr_cnt"] += int(s["tr_cnt"] or 0)
        agg["videos"] += 1
        if s["last_at"] and (agg["last_at"] is None or s["last_at"] > agg["last_at"]):
            agg["last_at"] = s["last_at"]

    animes = _anime_lookup(per_anime.keys())
    rows = []
    for aid, agg in per_anime.items():
        a = animes.get(aid, {})
        agg["name"] = a.get("name") or "(устсан анимэ)"
        agg["name_mn"] = a.get("name_mn") or ""
        agg["image_url"] = a.get("image_url") or ""
        agg["ep_avg"] = round(agg["ep_sum"] / agg["ep_cnt"], 2) if agg["ep_cnt"] else None
        agg["tr_avg"] = round(agg["tr_sum"] / agg["tr_cnt"], 2) if agg["tr_cnt"] else None
        if agg["last_at"]:
            agg["last_at"] = agg["last_at"] + timedelta(hours=8)
        rows.append(agg)

    if sort == "name":
        rows.sort(key=lambda r: r["name"].lower())
    elif sort == "count":
        rows.sort(key=lambda r: r["ep_cnt"] + r["tr_cnt"], reverse=True)
    elif sort == "translation":
        rows.sort(key=lambda r: (r["tr_avg"] or 0, r["tr_cnt"]), reverse=True)
    else:
        rows.sort(key=lambda r: (r["ep_avg"] or 0, r["ep_cnt"]), reverse=True)

    return render_template("admin_anime_ratings.html", rows=rows, sort=sort)


CLEAR_ENDPOINTS = {"home", "anime_detail"}   # өөрийн route-уудын функцийн нэрээр солино

@app.before_request
def clear_playback_on_navigation():
    if request.method != "GET":
        return
    if request.headers.get("Sec-Fetch-Dest") != "document":
        return
    if request.endpoint not in CLEAR_ENDPOINTS:
        return

    uid = session.get("user_id")
    if not uid or not ObjectId.is_valid(uid):
        return
    print(" 👻👻👻 >> --- > cleared")
    users_collection.update_one(
        {"_id": ObjectId(uid), "playback": {"$exists": True}},
        {"$unset": {"playback": ""}},
    )
import secrets

def mini_uuid(nbytes: int = 4) -> str:
    return secrets.token_hex(nbytes) 
def __compute_user_license(video_id , user, vtype='video'):
    _uuid = mini_uuid()
    print("🧿 🧿 🧿 >>>>> _uuid: " , _uuid)

    return True


def record_purchase(user_id, video_id, amount=0, payment_id=None, provider=None):
    """
    Төлбөр амжилттай болсон үед худалдан авалтыг бүртгэнэ.
    Аль хэдийн бүртгэлтэй бол давхар үүсгэхгүй.
    Буцаах утга: True = шинээр бүртгэв, False = өмнө нь бүртгэлтэй байсан.
    """
    user_id = user_id if isinstance(user_id, ObjectId) else str(user_id)
    video_oid = video_id if isinstance(video_id, ObjectId) else ObjectId(video_id)

    now = datetime.now(timezone.utc)

    try:
        result = purchases_collection.update_one(
            {"user_id": user_id, "video_id": video_oid},
            {
                "$setOnInsert": {
                    "user_id": user_id,
                    "video_id": str(video_oid),
                    "amount": amount,
                    "payment_id": payment_id,   # QPay invoice/transaction id
                    "provider": 'paylink',       # "qpay", "card" гэх мэт
                    "status": "paid",
                    "created_at": now,
                }
            },
            upsert=True,
        )
        return result.upserted_id is not None
    except DuplicateKeyError:
        return False
# Ангийн төрөл бүрийн үнэ (₮). Env-ээр өөрчилнө: PRICE_BASE, PRICE_PLUS, PRICE_PRO
def video_price(video):
    price_type = str(video.get("price_type") or "free").lower()
    if price_type == "free":
        return 0
    try:
        return int(os.getenv(f"PRICE_{price_type.upper()}", "1000"))
    except ValueError:
        return 1000


# Түрээсийн хугацаа (хоног). 0 бол хугацаагүй.
try:
    RENTAL_DAYS = int(os.getenv("RENTAL_DAYS", "30"))
except ValueError:
    RENTAL_DAYS = 30


def _id_variants(value):
    """str / ObjectId аль алинаар хадгалсан бичлэгийг олохын тулд хоёр хувилбарыг буцаана."""
    out = [str(value)]
    if ObjectId.is_valid(str(value)):
        out.append(ObjectId(str(value)))
    return out


def _active_paid_filter():
    """Хугацаа нь дуусаагүй (эсвэл expires_at байхгүй хуучин) paid бичлэг."""
    return {
        "status": "paid",
        "$or": [
            {"expires_at": {"$exists": False}},
            {"expires_at": None},
            {"expires_at": {"$gt": datetime.now(timezone.utc)}},
        ],
    }


def find_active_purchase(user_id, video_id):
    return purchases_collection.find_one({
        "user_id": {"$in": _id_variants(user_id)},
        "video_id": {"$in": _id_variants(video_id)},
        **_active_paid_filter(),
    })


def mark_purchase_paid(purchase_id):
    now = datetime.now(timezone.utc)
    update = {"status": "paid", "paid_at": now}
    doc = purchases_collection.find_one({"_id": purchase_id}, {"kind": 1, "plan": 1, "user_id": 1})
    if doc and doc.get("kind") == "plan":
        # Идэвхтэй багц байвал дуусах өдрөөс нь сунгана (хугацаа шатахгүй)
        current = active_plans(doc.get("user_id")).get(doc.get("plan"))
        update["expires_at"] = max(now, current or now) + timedelta(days=PLAN_DAYS)
    elif RENTAL_DAYS > 0:
        update["expires_at"] = now + timedelta(days=RENTAL_DAYS)
    purchases_collection.update_one(
        {"_id": purchase_id, "status": "pending"},
        {"$set": update},
    )


# ============================================================
# САРЫН БАГЦ — шинэ коллекц үүсгэхгүй, purchases-д kind="plan" бичлэгээр хадгална.
# Base багц идэвхтэй бол price_type="base" бүх анги PLAN_DAYS хоног үнэгүй.
# ============================================================
PLAN_DAYS = 30
PLANS = {
    "base": {"name": "Base", "covers": {"base"}, "enabled": True,
             "desc": "Base төрлийн бүх анги"},
    "plus": {"name": "Plus", "covers": {"base", "plus"}, "enabled": False,
             "desc": "Base + Plus төрлийн бүх анги"},
    "pro":  {"name": "Pro", "covers": {"base", "plus", "pro"}, "enabled": False,
             "desc": "Бүх төлбөртэй анги"},
}


def plan_price(plan):
    """Багцын үнэ (₮). Env: PLAN_PRICE_BASE, PLAN_PRICE_PLUS, PLAN_PRICE_PRO"""
    try:
        return int(os.getenv(f"PLAN_PRICE_{plan.upper()}", "5000"))
    except ValueError:
        return 5000


def active_plans(user_id):
    """{plan: expires_at (UTC)} — хэрэглэгчийн хугацаа нь дуусаагүй багцууд."""
    if not user_id:
        return {}
    out = {}
    for p in purchases_collection.find({
        "user_id": {"$in": _id_variants(user_id)},
        "kind": "plan",
        "status": "paid",
        "expires_at": {"$gt": datetime.now(timezone.utc)},
    }, {"plan": 1, "expires_at": 1}):
        plan, exp = p.get("plan"), p.get("expires_at")
        if plan not in PLANS or not isinstance(exp, datetime):
            continue
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if plan not in out or exp > out[plan]:
            out[plan] = exp
    return out


def plan_covered_types(user_id):
    """Идэвхтэй багцаар нээгдэх price_type-ууд, ж: {"base"}"""
    types = set()
    for plan in active_plans(user_id):
        types |= PLANS[plan]["covers"]
    return types


def has_video_access(user_id, video):
    """Үнэгүй, багцад багтсан, эсвэл тус ангийг түрээсэлсэн бол True."""
    price_type = str(video.get("price_type") or "free").lower()
    if price_type == "free":
        return True
    if price_type in plan_covered_types(user_id):
        return True
    return find_active_purchase(user_id, video["_id"]) is not None


def plan_cards(user=None):
    """Нүүр / профайл дээрх багцын картууд (template-ээс дуудна)."""
    uid = (user or {}).get("_id") or session.get("user_id")
    try:
        mine = active_plans(uid) if uid else {}
    except Exception as e:
        print("[plans] active_plans failed:", e)
        mine = {}
    cards = []
    for key, p in PLANS.items():
        exp = mine.get(key)
        cards.append({
            "key": key,
            "name": p["name"],
            "desc": p["desc"],
            "enabled": p["enabled"],
            "price": plan_price(key),
            "days": PLAN_DAYS,
            # Улаанбаатарын цагаар
            "expires": (exp + timedelta(hours=8)).strftime("%Y-%m-%d") if exp else None,
        })
    return cards


@app.context_processor
def _inject_plan_cards():
    return {"plan_cards": plan_cards}


# Paylink invoice status: pending / paid / canceled / expired
PAYLINK_CLOSED_STATUSES = {"canceled", "cancelled", "expired"}


def paylink_invoice_status(invid):
    """Paylink дээрх нэхэмжлэхийн status (жижиг үсгээр). Алдаа гарвал None."""
    try:
        result = check_invoice_paylink(invid)
    except Exception as e:
        print("❌ Paylink check error:", e)
        return None
    if result.get("response_code") != "RC000000":
        return None
    return str((result.get("response") or {}).get("status", "")).lower() or None


def paylink_invoice_paid(invid):
    """Paylink дээр нэхэмжлэх төлөгдсөн эсэх. Алдаа гарвал None."""
    status = paylink_invoice_status(invid)
    return None if status is None else status == "paid"


# ============================================================
# verify.mn QPay
# ============================================================
counters_collection = mongo_db["counters"]
QPAY_IDEM_COUNTER = "qpay_idempotency_key"
try:
    # 6 оронтой тоолуур — анх 100000-аас эхэлж, нэхэмжлэх бүрт +1
    counters_collection.update_one(
        {"_id": QPAY_IDEM_COUNTER}, {"$setOnInsert": {"seq": 100000}}, upsert=True
    )
except Exception as e:
    print("❌ counters init error:", e)


def next_idempotency_key():
    """Atomic +1 — олон worker зэрэг дуудсан ч давхардахгүй."""
    doc = counters_collection.find_one_and_update(
        {"_id": QPAY_IDEM_COUNTER},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return str(doc["seq"])


VERIFY_PAID_STATUSES = {"paid", "success", "succeeded", "completed"}
VERIFY_CLOSED_STATUSES = {"canceled", "cancelled", "expired", "failed"}


def _verify_body(data):
    """verify.mn хариуны үндсэн объект ({"data": {...}} хэлбэртэй байж болно)."""
    if not isinstance(data, dict):
        return {}
    for k in ("data", "invoice", "result"):
        if isinstance(data.get(k), dict):
            return {**data, **data[k]}
    return data


def verify_invoice_status(invoice_id):
    """verify.mn QPay нэхэмжлэхийн төлөв: paid / pending / canceled / expired. Алдаа бол None."""
    try:
        code, data = check_invoice_verify(invoice_id)
    except Exception as e:
        print("❌ verify.mn QPay check error:", e)
        return None
    if code != 200:
        print("❌ verify.mn QPay check failed:", invoice_id, code, data)
        return None
    body = _verify_body(data)
    # Жишээ хариу: {"invoiceId": ..., "status": "OPEN", "paidAt": null, "expiresAt": "2026-12-16T04:08:56.554Z"}
    if body.get("paid") is True or body.get("paidAt"):
        return "paid"
    status = str(body.get("status") or body.get("invoice_status")
                 or body.get("payment_status") or "").lower()
    if status in VERIFY_PAID_STATUSES:
        return "paid"
    if status in VERIFY_CLOSED_STATUSES:
        return "canceled" if status == "failed" else status
    expires_at = body.get("expiresAt") or body.get("expires_at")
    if expires_at:
        try:
            exp = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if exp < datetime.now(timezone.utc):
                return "expired"
        except ValueError:
            pass
    return "pending"   # OPEN гэх мэт


def invoice_status(purchase):
    """Худалдан авалтын нэхэмжлэхийг provider-оор нь шалгана. Алдаа бол None."""
    invid = (purchase or {}).get("payment_id")
    if not invid:
        return None
    if purchase.get("provider") == "qpay":
        return verify_invoice_status(invid)
    return paylink_invoice_status(invid)


# ============================================================
# ХУГАЦАА ХЭТЭРСЭН НЭХЭМЖЛЭХ ЦУЦЛАХ — pending бөгөөд 12 цагаас хуучин
# нэхэмжлэхийг Paylink дээр цуцалж, status="cancelled" болгоно.
# ============================================================
INVOICE_CANCEL_HOURS = int(os.getenv("INVOICE_CANCEL_HOURS", "12"))
INVOICE_CANCEL_INTERVAL = 30 * 60   # секунд тутам шалгана
INVOICE_CANCEL_RETRY = 60 * 60      # цуцлалт амжилтгүй бол 1 цагийн дараа дахин


def paylink_cancel_invoice(invid):
    """Paylink дээр нэхэмжлэх цуцлах. Амжилттай бол True."""
    try:
        result = cancel_invoice_paylink(invid)
    except Exception as e:
        print("❌ Paylink cancel error:", e)
        return False
    ok = result.get("response_code") == "RC000000"
    if not ok:
        print("❌ Paylink cancel failed:", invid, result)
    return ok


def cancel_stale_invoices(limit=50):
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=INVOICE_CANCEL_HOURS)
    done = {"cancelled": 0, "paid": 0, "failed": 0}

    for _ in range(limit):
        # Atomic claim — олон gunicorn worker нэг нэхэмжлэхийг давхар боловсруулахгүй
        p = purchases_collection.find_one_and_update(
            {
                "created_at": {"$lt": cutoff},
                # QPay (verify.mn) нэхэмжлэхийг verify өөрөө 24 цагт EXPIRED болгодог — цуцлахгүй
                "provider": {"$ne": "qpay"},
                "$or": [
                    {"status": "pending", "cancel_retry_at": {"$exists": False}},
                    {"status": "pending", "cancel_retry_at": {"$lt": now}},
                    # worker унаж гацсан claim (10 минутаас хуучин)
                    {"status": "cancelling", "cancel_claimed_at": {"$lt": now - timedelta(minutes=10)}},
                ],
            },
            {"$set": {"status": "cancelling", "cancel_claimed_at": now}},
            return_document=ReturnDocument.AFTER,
        )
        if not p:
            break

        invid = p.get("payment_id")
        # Цуцлахаас өмнө Paylink дээрх төлвийг шалгана — төлсөн хүний эрхийг алдагдуулахгүй
        pl_status = invoice_status(p) if invid else "canceled"
        if pl_status == "paid":
            purchases_collection.update_one({"_id": p["_id"]}, {"$set": {"status": "pending"}})
            mark_purchase_paid(p["_id"])
            done["paid"] += 1
            continue

        # Paylink талдаа аль хэдийн canceled/expired бол цуцлах API дуудахгүй
        already_closed = pl_status in PAYLINK_CLOSED_STATUSES
        if pl_status is None or (not already_closed and not paylink_cancel_invoice(invid)):
            # Paylink хариу өгсөнгүй — дараа дахин оролдоно
            purchases_collection.update_one(
                {"_id": p["_id"]},
                {"$set": {"status": "pending", "cancel_retry_at": now + timedelta(seconds=INVOICE_CANCEL_RETRY)}},
            )
            done["failed"] += 1
            continue

        purchases_collection.update_one(
            {"_id": p["_id"]},
            {"$set": {"status": "cancelled", "cancelled_at": now,
                      "paylink_status": pl_status if already_closed else "canceled"},
             "$unset": {"cancel_retry_at": ""}},
        )
        done["cancelled"] += 1

    if any(done.values()):
        print(f"[INVOICE CANCEL] {done}")
    return done


def _invoice_cancel_loop():
    time.sleep(60)   # app бүрэн ачаалагдтал хүлээнэ
    while True:
        try:
            cancel_stale_invoices()
        except Exception as e:
            print("[INVOICE CANCEL] error:", e)
        time.sleep(INVOICE_CANCEL_INTERVAL)


threading.Thread(target=_invoice_cancel_loop, daemon=True, name="invoice-cancel").start()


def get_paid_video_ids(user_id, videos):
    """Хэрэглэгчийн худалдаж авсан (хугацаа нь дуусаагүй) video_id-уудын set буцаана."""
    if not user_id or not videos:
        return set()

    video_ids = []
    for v in videos:
        video_ids.extend(_id_variants(v["_id"]))
    purchases = purchases_collection.find(
        {
            "user_id": {"$in": _id_variants(user_id)},
            "video_id": {"$in": video_ids},
            **_active_paid_filter(),
        },
        {"video_id": 1},
    )
    ids = {str(p["video_id"]) for p in purchases}
    # Идэвхтэй багцад багтах төрлийн ангиуд мөн нээлттэй
    covered = plan_covered_types(user_id)
    if covered:
        ids |= {str(v["_id"]) for v in videos
                if str(v.get("price_type") or "free").lower() in covered}
    return ids


def watch_og_meta(video_id):
    """/watch/<id> link-ийг чатад илгээхэд гарах preview (анги + анимэгийн зураг)."""
    if not ObjectId.is_valid(video_id):
        return {}
    video = videos_collection.find_one(
        {"_id": ObjectId(video_id), "is_uploaded": True},
        {"title": 1, "episode_number": 1, "anime_id": 1, "screenshot": 1},
    )
    if not video:
        return {}
    anime = {}
    if video.get("anime_id") and ObjectId.is_valid(str(video["anime_id"])):
        anime = anime_collection.find_one(
            {"_id": ObjectId(str(video["anime_id"]))},
            {"name": 1, "name_mn": 1, "image_url": 1, "description": 1},
        ) or {}
    name = anime.get("name") or video.get("title") or "Аниме"
    ep = video.get("episode_number")
    title = f"{name}" + (f" — {ep}-р анги" if ep is not None else "") + " | Nirgee"
    desc = (anime.get("description") or f"{name} Монгол хадмалтай үзээрэй.").strip()
    return {
        "og_title": title,
        "og_description": desc[:160],
        "og_image": (video.get("screenshot") or {}).get("url") or anime.get("image_url") or None,
        "og_url": f"https://nirgee.tech/watch/{video_id}",
    }


@app.get("/watch/<video_id>")
def watch_video(video_id):
    user = get_current_user()
    if not user:
        # Нэвтрээгүй (чатын preview bot г.м.) — нэвтрэх хуудсыг ангийн preview-тэй харуулна
        return render_template("login.html", **watch_og_meta(video_id))

    if not ObjectId.is_valid(video_id):
        abort(404)

    video = videos_collection.find_one({
        "_id": ObjectId(video_id),
        "is_uploaded": True,
    })
    if not video:
        abort(404)

    price_type = video.get('price_type' , 'free') 

    print("🌠 🌠 🌠 price_type : " , price_type)

    save_watch_history(user, video)   

    video["id"] = str(video["_id"])

    token = secrets.token_urlsafe(24)
    # Өмнөх ангийн сесс энд дарагдаж автоматаар хүчингүй болно
    r= users_collection.update_one(
        {"_id": user["_id"]},
        {"$set": {"playback": {
            "video_id": str(video["_id"]),
            "token": token,
            "last_seen": time.time(),
            "ua": request.headers.get("User-Agent", ""),
        }}}
    )

    anime = None
    prev_video = None
    next_video = None

    anime_id = video.get("anime_id")
    current_episode = video.get("episode_number")

    print("anime_id:", anime_id)
    print("current_episode:", current_episode)

    if anime_id:

        anime = anime_collection.find_one({
            "_id": anime_id
        })

        if anime:
            anime["id"] = str(anime["_id"])

        # episode_number байгаа үед previous / next хайна
        if current_episode is not None:

            prev_video = videos_collection.find_one(
                {
                    "anime_id": anime_id,
                    "is_uploaded": True,
                    "episode_number": {
                        "$lt": current_episode
                    }
                },
                sort=[
                    ("episode_number", -1)
                ]
            )

            next_video = videos_collection.find_one(
                {
                    "anime_id": anime_id,
                    "is_uploaded": True,
                    "episode_number": {
                        "$gt": current_episode
                    }
                },
                sort=[
                    ("episode_number", 1)
                ]
            )

            if prev_video:
                prev_video["id"] = str(prev_video["_id"])

            if next_video:
                next_video["id"] = str(next_video["_id"])

    resume_at = get_progress(user["_id"], str(video["_id"])) if user else 0
    stream_url = url_for("stream_video", video_id=str(video["_id"]), t=token)
    return render_template(
        "watch.html",
        video=video,
        anime=anime,
        prev_video=prev_video,
        token=token,
        resume_at=resume_at,
        next_video=next_video,
        stream_url=stream_url,
        
    )
    
@app.get("/dashboard")
@login_required
def dashboard():
    user = current_user()
    return render_template("dashboard.html", user=user, display_phone=display_phone, is_admin_user=is_admin(user) )


@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    user = current_user()

    if request.method == "POST":
        # Email-ийг энд өөрчлөхгүй — зөвхөн /profile/email/* (код баталгаажуулалт)-аар
        nickname = (request.form.get("nickname") or "").strip()
        birthdate = (request.form.get("birthdate") or "").strip()
        bio = (request.form.get("bio") or "").strip()

        if not 2 <= len(nickname) <= 50:
            flash("Nickname 2-50 тэмдэгт байна.", "danger")
            return redirect(url_for("profile"))

        if birthdate:
            try:
                parsed = datetime.strptime(birthdate, "%Y-%m-%d").date()
                if parsed > datetime.now().date():
                    raise ValueError
            except ValueError:
                flash("Төрсөн огноо буруу байна.", "danger")
                return redirect(url_for("profile"))

        if len(bio) > 500:
            flash("Bio 500 тэмдэгтээс ихгүй байна.", "danger")
            return redirect(url_for("profile"))

        update = {
            "$set": {
                "nickname": nickname,
                "birthdate": birthdate or None,
                "bio": bio,
                "updated_at": datetime.utcnow(),
            }
        }

        mongo.db.users.update_one({"_id": user["_id"]}, update)
        flash("Profile хадгалагдлаа.", "success")

        return redirect(url_for("profile"))
    fav_ids = get_user_favorites(user["_id"], limit=60)
    history_rows = get_user_history(user["_id"], limit=30)

    # Хоёр жагсаалтын anime-г Mongo-оос нэг дор авах
    need = list({*fav_ids, *[h["anime_id"] for h in history_rows]})
    animes = {}
    if need:
        for a in anime_collection.find(            # <-- өөрийн anime collection-ийн нэр
            {"_id": {"$in": [_to_query_id(i) for i in need]}},
            {"name": 1, "image_url": 1},
        ):
            animes[str(a["_id"])] = a

    favorites = [
        {"id": i, "name": animes[i].get("name"), "image": animes[i].get("image_url")}
        for i in fav_ids if i in animes
    ]
    history = []
    for h in history_rows:
        a = animes.get(h["anime_id"], {})
        history.append({
            "anime_id": h["anime_id"],
            "video_id": h["video_id"],
            "anime_name": a.get("name") or "—",
            "episode": h["name"] or "",
            "image": a.get("image_url"),
            "watched_at": h["watched_at"] + timedelta(hours=8),   # Улаанбаатар
        })

    pending = user.get("email_pending") or {}
    exp = pending.get("expires_at")
    if isinstance(exp, datetime) and exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    pending_email = pending.get("email") if exp and exp > datetime.now(timezone.utc) else None

    return render_template("profile.html", user=user, history=history,
    display_phone=display_phone , favorites=favorites, pending_email=pending_email)


# ============================================================
# EMAIL БАТАЛГААЖУУЛАЛТ — Resend (https://resend.com) HTTP API-аар 6 оронтой код
# илгээнэ. Env: RESEND_API_KEY, EMAIL_FROM (жишээ: "Nirgee <no-reply@nirgee.tech>").
# Кодыг hash-лаад users.email_pending-д хадгална; зөв оруулбал users.email,
# users.email_verified_at болно.
# ============================================================
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
EMAIL_CODE_TTL = 10 * 60          # код 10 минут хүчинтэй
EMAIL_RESEND_GAP = 60             # дахин илгээхийн өмнө 60 сек хүлээнэ
EMAIL_MAX_SENDS_PER_DAY = 5
EMAIL_MAX_ATTEMPTS = 5            # нэг код дээр буруу оролдлого


def send_email_code(to_email, code):
    api_key = os.getenv("RESEND_API_KEY")
    sender = os.getenv("EMAIL_FROM")
    if not api_key or not sender:
        print("❌ [EMAIL] RESEND_API_KEY / EMAIL_FROM тохируулаагүй")
        return False
    html = (
        '<div style="font-family:Arial,sans-serif;font-size:15px;color:#222">'
        "<p>Сайн байна уу,</p>"
        "<p>Nirgee дээр email хаягаа баталгаажуулах код:</p>"
        f'<p style="font-size:30px;font-weight:bold;letter-spacing:6px">{code}</p>'
        "<p>Код 10 минут хүчинтэй. Хэрэв та хүсээгүй бол энэ захидлыг үл тоомсорлоно уу.</p>"
        "</div>"
    )
    try:
        r = requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {api_key}"},
            json={"from": sender, "to": [to_email],
                  "subject": f"Nirgee баталгаажуулах код: {code}", "html": html},
            timeout=10,
        )
    except requests.RequestException as e:
        print("❌ [EMAIL] send failed:", repr(e))
        return False
    if r.status_code >= 300:
        print("❌ [EMAIL] send failed:", r.status_code, r.text[:300])
        return False
    return True


@app.post("/profile/email/send")
@login_required
def profile_email_send():
    user = current_user()
    email = str((request.get_json(silent=True) or {}).get("email") or "").strip().lower()
    if not EMAIL_RE.match(email) or len(email) > 254:
        return jsonify({"ok": False, "error": "Email хаяг буруу байна."}), 400
    if email == (user.get("email") or "") and user.get("email_verified_at"):
        return jsonify({"ok": False, "error": "Энэ email аль хэдийн баталгаажсан."}), 400
    if users_collection.find_one({"email": email, "_id": {"$ne": user["_id"]}}, {"_id": 1}):
        return jsonify({"ok": False, "error": "Энэ email өөр хэрэглэгч дээр бүртгэлтэй байна."}), 409

    now = datetime.now(timezone.utc)
    pending = user.get("email_pending") or {}
    sent_at = pending.get("sent_at")
    if isinstance(sent_at, datetime):
        sent_at = sent_at if sent_at.tzinfo else sent_at.replace(tzinfo=timezone.utc)
        wait = EMAIL_RESEND_GAP - (now - sent_at).total_seconds()
        if wait > 0:
            return jsonify({"ok": False, "error": f"{int(wait) + 1} секундын дараа дахин илгээнэ үү."}), 429

    # Өдрийн илгээлтийн тоо (Улаанбаатарын өдрөөр)
    today = (now + timedelta(hours=8)).strftime("%Y-%m-%d")
    sends_today = pending.get("sends", 0) if pending.get("day") == today else 0
    if sends_today >= EMAIL_MAX_SENDS_PER_DAY:
        return jsonify({"ok": False, "error": "Өнөөдрийн илгээх хязгаар дууслаа. Маргааш дахин оролдоно уу."}), 429

    code = f"{secrets.randbelow(1_000_000):06d}"
    if not send_email_code(email, code):
        return jsonify({"ok": False, "error": "Email илгээж чадсангүй. Дараа дахин оролдоно уу."}), 502

    users_collection.update_one({"_id": user["_id"]}, {"$set": {"email_pending": {
        "email": email,
        "code_hash": generate_password_hash(code),
        "expires_at": now + timedelta(seconds=EMAIL_CODE_TTL),
        "sent_at": now,
        "attempts": 0,
        "day": today,
        "sends": sends_today + 1,
    }}})
    return jsonify({"ok": True, "email": email})


@app.post("/profile/email/verify")
@login_required
def profile_email_verify():
    user = current_user()
    code = str((request.get_json(silent=True) or {}).get("code") or "").strip()
    pending = user.get("email_pending") or {}
    exp = pending.get("expires_at")
    if isinstance(exp, datetime) and exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    if not pending.get("code_hash") or not exp or exp < datetime.now(timezone.utc):
        return jsonify({"ok": False, "error": "Кодын хугацаа дууссан. Дахин илгээнэ үү."}), 400
    if pending.get("attempts", 0) >= EMAIL_MAX_ATTEMPTS:
        return jsonify({"ok": False, "error": "Олон удаа буруу оруулсан. Шинэ код авна уу."}), 429

    if not check_password_hash(pending["code_hash"], code):
        users_collection.update_one({"_id": user["_id"]}, {"$inc": {"email_pending.attempts": 1}})
        return jsonify({"ok": False, "error": "Код буруу байна."}), 400

    try:
        users_collection.update_one(
            {"_id": user["_id"]},
            {"$set": {"email": pending["email"], "email_verified_at": datetime.now(timezone.utc)},
             "$unset": {"email_pending": ""}},
        )
    except DuplicateKeyError:
        return jsonify({"ok": False, "error": "Энэ email өөр хэрэглэгч дээр бүртгэлтэй байна."}), 409
    return jsonify({"ok": True, "email": pending["email"]})


@app.post("/profile/email/remove")
@login_required
def profile_email_remove():
    user = current_user()
    if not user.get("phone"):
        return jsonify({"ok": False, "error": "Утасгүй бүртгэл тул email-ээ устгах боломжгүй (нэвтрэх арга алга болно)."}), 400
    users_collection.update_one(
        {"_id": user["_id"]},
        {"$unset": {"email": "", "email_verified_at": "", "email_pending": "",
                    "email_pin_hash": "", "email_pin_set_at": ""}},
    )
    return jsonify({"ok": True})


# ============================================================
# EMAIL + PIN НЭВТРЭЛТ — email баталгаажуулсан хэрэглэгч profile дээрээ 6 оронтой
# PIN үүсгэнэ (users.email_pin_hash). Дараа нь login хуудасны "Email" табаар
# email + PIN-ээр нэвтэрнэ. Утасны нэвтрэлт (verify.mn / admin PIN) өөрчлөгдөхгүй.
# PIN-ээ мартвал утсаараа нэвтэрч profile дээрээ шинээр тохируулна.
# ============================================================
EMAIL_PIN_RE = re.compile(r"^\d{6}$")


def email_pin_error(pin):
    """PIN буруу бол алдааны текст, зөв бол None."""
    if not EMAIL_PIN_RE.match(pin or ""):
        return "PIN яг 6 оронтой тоо байна."
    if len(set(pin)) == 1 or pin in ("123456", "654321", "012345", "123123"):
        return "Хэт амархан PIN байна. Өөр PIN сонгоно уу."
    return None


@app.post("/profile/email/pin")
@login_required
def profile_email_pin():
    user = current_user()
    if not (user.get("email") and user.get("email_verified_at")):
        return jsonify({"ok": False, "error": "Эхлээд email хаягаа баталгаажуулна уу."}), 400
    pin = str((request.get_json(silent=True) or {}).get("pin") or "").strip()
    err = email_pin_error(pin)
    if err:
        return jsonify({"ok": False, "error": err}), 400
    users_collection.update_one(
        {"_id": user["_id"]},
        {"$set": {"email_pin_hash": generate_password_hash(pin), "email_pin_set_at": utcnow()}},
    )
    return jsonify({"ok": True})


@app.post("/profile/email/pin/remove")
@login_required
def profile_email_pin_remove():
    user = current_user()
    if not user.get("phone"):
        return jsonify({"ok": False, "error": "Утасгүй бүртгэл тул PIN-ээ устгах боломжгүй. Солих боломжтой."}), 400
    users_collection.update_one({"_id": user["_id"]},
                                {"$unset": {"email_pin_hash": "", "email_pin_set_at": ""}})
    return jsonify({"ok": True})


@app.post("/auth/email")
def auth_email():
    email = (request.form.get("email") or "").strip().lower()
    pin = (request.form.get("pin") or "").strip()
    page = dict(tab="email", email=email)
    bad = "Email эсвэл PIN код буруу байна."
    if not EMAIL_RE.match(email) or len(email) > 254 or not EMAIL_PIN_RE.match(pin):
        return render_template("login.html", **page, error=bad)

    # IP болон email-ээр хоёуланг нь түгжинэ (5 буруу → 10 мин)
    ip_key, email_key = f"ip:{_pin_client_ip()}", f"email:{email}"
    left = _upin_locked(ip_key, email_key)
    if left > 0:
        return render_template("login.html", **page,
                               error=f"Олон удаа буруу оруулсан. {int(left // 60) + 1} минутын дараа дахин оролдоно уу.")

    user = users_collection.find_one({
        "email": email,
        "email_verified_at": {"$exists": True},
        "email_pin_hash": {"$exists": True},
    })
    try:
        ok = bool(user) and check_password_hash(user["email_pin_hash"], pin)
    except Exception:
        ok = False
    if not ok:
        _upin_fail(ip_key, email_key)
        print(f"⚠️ Email PIN буруу: email={email} ip={ip_key[3:]}")
        return render_template("login.html", **page, error=bad)

    _upin_fails.pop(ip_key, None)
    _upin_fails.pop(email_key, None)
    _start_user_session(user)
    return redirect(url_for("home"))


# ============================================================
# EMAIL-ЭЭР БҮРТГҮҮЛЭХ / PIN СЭРГЭЭХ — нэвтрээгүй хүн email-дээ ирсэн кодоор
# баталгаажуулаад 6 оронтой PIN тохируулна.
#   • Email шинэ бол: утасгүй (phone талбаргүй) хэрэглэгч үүснэ, nickname нь
#     user-1001, user-1002 ... дараалалтай; profile дээрээ сольж болно.
#   • Email аль нэг хэрэглэгч дээр бүртгэлтэй бол: тэр хэрэглэгчийн email PIN-ийг
#     шинээр тохируулна (PIN мартсан үед). Код баталгаажихаас өмнө email
#     бүртгэлтэй эсэхийг хэлэхгүй.
# Түр төлөвийг session["reg"]-д хадгална (шинэ collection үүсгэхгүй).
# ============================================================
REG_IP_MAX_SENDS_PER_DAY = 20
_reg_sends = {}   # "email:x" / "ip:x" -> (day, count, last_sent_ts)  (worker бүрийн санах ойд)


def _reg_send_check(email, ip):
    """Илгээж болох бол None, болохгүй бол алдааны текст."""
    now = time.time()
    today = (utcnow() + timedelta(hours=8)).strftime("%Y-%m-%d")
    e_day, e_cnt, e_last = _reg_sends.get(f"email:{email}", (today, 0, 0))
    i_day, i_cnt, _ = _reg_sends.get(f"ip:{ip}", (today, 0, 0))
    e_cnt = e_cnt if e_day == today else 0
    i_cnt = i_cnt if i_day == today else 0
    wait = EMAIL_RESEND_GAP - (now - e_last)
    if wait > 0:
        return f"{int(wait) + 1} секундын дараа дахин илгээнэ үү."
    if e_cnt >= EMAIL_MAX_SENDS_PER_DAY or i_cnt >= REG_IP_MAX_SENDS_PER_DAY:
        return "Өнөөдрийн илгээх хязгаар дууслаа. Маргааш дахин оролдоно уу."
    return None


def _reg_send_mark(email, ip):
    now = time.time()
    today = (utcnow() + timedelta(hours=8)).strftime("%Y-%m-%d")
    for key in (f"email:{email}", f"ip:{ip}"):
        day, cnt, _ = _reg_sends.get(key, (today, 0, 0))
        _reg_sends[key] = (today, (cnt if day == today else 0) + 1, now)


def next_user_nickname():
    """Хамгийн их user-NNNN дугаараас нэгээр их nickname (эхнийх нь user-1001)."""
    rx = re.compile(r"^user-(\d+)$", re.I)
    nums = []
    for d in users_collection.find({"nickname": {"$regex": r"^user-\d+$", "$options": "i"}},
                                   {"nickname": 1}):
        m = rx.match(d.get("nickname") or "")
        if m:
            nums.append(int(m.group(1)))
    return f"user-{max(nums, default=1000) + 1}"


def _reg_state():
    reg = session.get("reg")
    if not isinstance(reg, dict):
        return None
    if reg.get("exp", 0) < time.time():
        session.pop("reg", None)
        return None
    return reg


def _reg_render(**ctx):
    reg = _reg_state()
    step = "email"
    if reg:
        step = "pin" if reg.get("verified") else "code"
    return render_template("register_email.html", step=step, reg=reg or {}, **ctx)


@app.get("/register/email")
def register_email():
    if get_current_user():
        return redirect(url_for("home"))
    return _reg_render()


@app.get("/register/email/restart")
def register_email_restart():
    session.pop("reg", None)
    return redirect(url_for("register_email"))


@app.post("/register/email/send")
def register_email_send():
    if get_current_user():
        return redirect(url_for("home"))
    email = (request.form.get("email") or "").strip().lower()
    if not EMAIL_RE.match(email) or len(email) > 254:
        session.pop("reg", None)
        return _reg_render(error="Email хаяг буруу байна.", email=email)

    ip = _pin_client_ip()
    err = _reg_send_check(email, ip)
    if err:
        return _reg_render(error=err, email=email)

    code = f"{secrets.randbelow(1_000_000):06d}"
    if not send_email_code(email, code):
        return _reg_render(error="Email илгээж чадсангүй. Дараа дахин оролдоно уу.", email=email)
    _reg_send_mark(email, ip)

    session["reg"] = {
        "email": email,
        "code_hash": generate_password_hash(code),
        "exp": time.time() + EMAIL_CODE_TTL,
        "attempts": 0,
        "verified": False,
    }
    return redirect(url_for("register_email"))


@app.post("/register/email/verify")
def register_email_verify():
    reg = _reg_state()
    if not reg or reg.get("verified"):
        return redirect(url_for("register_email"))
    if reg.get("attempts", 0) >= EMAIL_MAX_ATTEMPTS:
        session.pop("reg", None)
        return _reg_render(error="Олон удаа буруу оруулсан. Шинэ код авна уу.")

    code = (request.form.get("code") or "").strip()
    if not check_password_hash(reg["code_hash"], code):
        reg["attempts"] = reg.get("attempts", 0) + 1
        session["reg"] = reg
        return _reg_render(error="Код буруу байна.")

    existing = users_collection.find_one({"email": reg["email"]}, {"nickname": 1})
    reg.update({
        "verified": True,
        "code_hash": None,
        "existing_id": str(existing["_id"]) if existing else None,
        "existing_name": (existing.get("nickname") or "") if existing else "",
        "exp": time.time() + EMAIL_CODE_TTL,   # PIN тохируулах 10 минут
    })
    session["reg"] = reg
    return redirect(url_for("register_email"))


@app.post("/register/email/finish")
def register_email_finish():
    reg = _reg_state()
    if not reg or not reg.get("verified"):
        return redirect(url_for("register_email"))

    pin = (request.form.get("pin") or "").strip()
    pin2 = (request.form.get("pin2") or "").strip()
    err = email_pin_error(pin) or (None if pin == pin2 else "PIN таарахгүй байна.")
    if err:
        return _reg_render(error=err)

    now = utcnow()
    pin_hash = generate_password_hash(pin)

    # PIN сэргээх — email бүртгэлтэй хэрэглэгч
    if reg.get("existing_id"):
        user = users_collection.find_one({"_id": ObjectId(reg["existing_id"]), "email": reg["email"]})
        if not user:
            session.pop("reg", None)
            return _reg_render(error="Хэрэглэгч олдсонгүй. Дахин оролдоно уу.")
        users_collection.update_one(
            {"_id": user["_id"]},
            {"$set": {"email_pin_hash": pin_hash, "email_pin_set_at": now,
                      "email_verified_at": user.get("email_verified_at") or datetime.now(timezone.utc)}},
        )
        _start_user_session(user)
        return redirect(url_for("home"))

    # Шинэ хэрэглэгч — phone талбаргүй
    new_user = {
        "nickname": next_user_nickname(),
        "email": reg["email"],
        "email_verified_at": datetime.now(timezone.utc),
        "email_pin_hash": pin_hash,
        "email_pin_set_at": now,
        "birthdate": None,
        "bio": "",
        "created_at": now,
        "last_login_at": now,
        "is_active": True,
        "auth_method": "email",
    }
    try:
        new_user["_id"] = users_collection.insert_one(new_user).inserted_id
    except DuplicateKeyError:
        session.pop("reg", None)
        return _reg_render(error="Энэ email бүртгэлтэй байна. Дахин оролдвол PIN-ээ шинээр тохируулна.")
    print(f"🆕 Email-ээр бүртгүүллээ: {new_user['nickname']}")
    _start_user_session(new_user)
    return redirect(url_for("home"))


# ============================================================
# GOOGLE НЭВТРЭЛТ — OAuth 2.0 / OpenID Connect (authorization code flow).
# Env: GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET; хүсвэл GOOGLE_REDIRECT_URI
# (өгөөгүй бол <scheme>://<host>/auth/google/callback). Google Cloud Console-ийн
# "Authorized redirect URIs"-д яг ижил URL байх ёстой.
# Хэрэглэгч олох дараалал: users.google_sub → баталгаажсан users.email (холбоно)
# → байхгүй бол шинэ утасгүй хэрэглэгч (nickname user-NNNN).
# Token-ийг Google-ээс серверээс сервер рүү TLS-ээр шууд авдаг тул id_token
# гарын үсэг шалгах шаардлагагүй; userinfo endpoint-оос мэдээллээ авна.
# ============================================================
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"


def _google_redirect_uri():
    env_uri = (os.getenv("GOOGLE_REDIRECT_URI") or "").strip()
    if env_uri:
        return env_uri
    # Render proxy-ийн ард request.scheme нь http байдаг
    scheme = (request.headers.get("X-Forwarded-Proto") or request.scheme).split(",")[0].strip()
    return f"{scheme}://{request.host}/auth/google/callback"


def google_nickname(info):
    """Google профайлын нэрийг nickname болгоно. Давхардвал "Нэр 2", "Нэр 3"...;
    нэр байхгүй/богино эсвэл бүгд давхардвал user-NNNN."""
    name = re.sub(r"\s+", " ", str(info.get("name") or info.get("given_name") or "")).strip()[:27]
    if len(name) < 2:
        return next_user_nickname()
    for i in range(1, 20):
        cand = name if i == 1 else f"{name} {i}"
        if not users_collection.find_one(
                {"nickname": {"$regex": f"^{re.escape(cand)}$", "$options": "i"}}, {"_id": 1}):
            return cand
    return next_user_nickname()


def _google_fail(msg):
    return render_template("login.html", tab="email", error=msg)


@app.get("/auth/google")
def auth_google():
    if get_current_user():
        return redirect(url_for("home"))
    if not google_login_available():
        return _google_fail("Google-ээр нэвтрэх түр хаалттай байна.")
    state = secrets.token_urlsafe(24)
    session["google_state"] = state
    params = {
        "client_id": os.getenv("GOOGLE_CLIENT_ID"),
        "redirect_uri": _google_redirect_uri(),
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "prompt": "select_account",
    }
    return redirect(f"{GOOGLE_AUTH_URL}?{urlencode(params)}")


@app.get("/auth/google/callback")
def auth_google_callback():
    expected = session.pop("google_state", None)
    if request.args.get("error"):
        # Хэрэглэгч "Цуцлах" дарсан г.м.
        return _google_fail("Google-ээр нэвтрэх цуцлагдлаа.")
    state = request.args.get("state") or ""
    if not expected or not secrets.compare_digest(state, expected):
        return _google_fail("Хүсэлтийн хугацаа дууссан. Дахин оролдоно уу.")
    if not google_login_available():
        return _google_fail("Google-ээр нэвтрэх түр хаалттай байна.")
    code = request.args.get("code")
    if not code:
        return _google_fail("Google-ээс код ирсэнгүй. Дахин оролдоно уу.")

    try:
        tok = requests.post(GOOGLE_TOKEN_URL, data={
            "code": code,
            "client_id": os.getenv("GOOGLE_CLIENT_ID"),
            "client_secret": os.getenv("GOOGLE_CLIENT_SECRET"),
            "redirect_uri": _google_redirect_uri(),
            "grant_type": "authorization_code",
        }, timeout=10)
        if tok.status_code != 200:
            print("❌ [GOOGLE] token:", tok.status_code, tok.text[:300])
            return _google_fail("Google-ээр нэвтэрч чадсангүй. Дахин оролдоно уу.")
        access_token = tok.json().get("access_token")
        info = requests.get(GOOGLE_USERINFO_URL,
                            headers={"Authorization": f"Bearer {access_token}"}, timeout=10)
        if info.status_code != 200:
            print("❌ [GOOGLE] userinfo:", info.status_code, info.text[:300])
            return _google_fail("Google-ээс мэдээлэл авч чадсангүй.")
        info = info.json()
    except (requests.RequestException, ValueError) as e:
        print("❌ [GOOGLE] request failed:", repr(e))
        return _google_fail("Google-тэй холбогдож чадсангүй. Дахин оролдоно уу.")

    sub = str(info.get("sub") or "")
    email = str(info.get("email") or "").strip().lower()
    if not sub or not email or info.get("email_verified") is not True:
        return _google_fail("Google бүртгэлийн email баталгаажаагүй байна.")

    now = utcnow()
    user = users_collection.find_one({"google_sub": sub})
    if not user:
        # Баталгаажсан email-тэй хэрэглэгч (утсаар орж Gmail-ээ баталгаажуулсан г.м.)
        user = users_collection.find_one({"email": email, "email_verified_at": {"$exists": True}})
        if user:
            if user.get("google_sub") and user["google_sub"] != sub:
                return _google_fail("Энэ email өөр Google бүртгэлтэй холбогдсон байна.")
            users_collection.update_one({"_id": user["_id"]},
                                        {"$set": {"google_sub": sub, "google_linked_at": now}})
    if not user:
        if users_collection.find_one({"email": email}, {"_id": 1}):
            return _google_fail("Энэ email өөр бүртгэл дээр байна.")
        user = {
            "nickname": google_nickname(info),
            "email": email,
            "email_verified_at": datetime.now(timezone.utc),
            "google_sub": sub,
            "google_linked_at": now,
            "birthdate": None,
            "bio": "",
            "created_at": now,
            "last_login_at": now,
            "is_active": True,
            "auth_method": "google",
        }
        try:
            user["_id"] = users_collection.insert_one(user).inserted_id
        except DuplicateKeyError:
            return _google_fail("Энэ email бүртгэлтэй байна. Дахин оролдоно уу.")
        print(f"🆕 Google-ээр бүртгүүллээ: {user['nickname']}")

    _start_user_session(user)
    return redirect(url_for("home"))


@app.post("/profile/image")
@login_required
def upload_profile_image():
    user = current_user()
    image = request.files.get("profile_image")

    if not image or not image.filename:
        flash("Зураг сонгоно уу.", "danger")
        return redirect(url_for("profile"))

    if request.content_length and request.content_length > PROFILE_IMAGE_MAX_MB * 1024 * 1024:
        flash(f"Зураг {PROFILE_IMAGE_MAX_MB}MB-аас их байна.", "danger")
        return redirect(url_for("profile"))

    ext = image.filename.rsplit(".", 1)[-1].lower() if "." in image.filename else ""
    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        flash("JPG, PNG эсвэл WEBP зураг ашиглана уу.", "danger")
        return redirect(url_for("profile"))

    try:
        result = cloudinary.uploader.upload(
            image,
            folder="render_server/profile_images",
            public_id=f"user_{user['_id']}",
            overwrite=True,
            invalidate=True,
            transformation=[
                {"width": 800, "height": 800, "crop": "fill", "gravity": "face"},
                {"quality": PROFILE_IMAGE_QUALITY, "fetch_format": "auto"},
            ],
        )

        mongo.db.users.update_one(
            {"_id": user["_id"]},
            {"$set": {
                "profile_image_url": result.get("secure_url"),
                "profile_image_public_id": result.get("public_id"),
                "updated_at": datetime.utcnow(),
            }}
        )
        flash("Profile зураг шинэчлэгдлээ.", "success")
    except Exception as exc:
        print("Cloudinary upload error:", exc)
        flash("Зураг upload хийхэд алдаа гарлаа.", "danger")

    return redirect(url_for("profile"))


@app.post("/profile/image/remove")
@login_required
def remove_profile_image():
    user = current_user()
    public_id = user.get("profile_image_public_id")

    if public_id:
        try:
            cloudinary.uploader.destroy(public_id, invalidate=True)
        except Exception as exc:
            print("Cloudinary destroy warning:", exc)

    mongo.db.users.update_one(
        {"_id": user["_id"]},
        {"$set": {
            "profile_image_url": None,
            "profile_image_public_id": None,
            "updated_at": datetime.utcnow(),
        }}
    )
    flash("Profile зураг устгагдлаа.", "success")
    return redirect(url_for("profile"))


VIDEO_EXTENSIONS = {"mp4", "mkv", "webm", "mov", "avi", "m4v"}


def save_video_metadata_to_django_onrender(payload):
    base_url = os.getenv("DJANGO_API_URL", "").strip()
    if not base_url:
        return {
            "configured": False,
            "saved": False,
            "message": "DJANGO_API_URL тохируулаагүй байна.",
        }

    url = f"{base_url.rstrip('/')}/api/videos/create/"
    headers = {"Content-Type": "application/json"}
    api_key = os.getenv("DJANGO_API_KEY", "").strip()
    if api_key:
        headers["X-API-Key"] = api_key

    try:
        response = requests.post(url, json=payload, headers=headers, timeout=30)
        try:
            body = response.json()
        except Exception:
            body = {"raw": response.text[:1000]}

        return {
            "configured": True,
            "saved": response.ok,
            "status_code": response.status_code,
            "response": body,
        }
    except Exception as exc:
        return {
            "configured": True,
            "saved": False,
            "error": str(exc),
        }


@app.get("/uploader")
@admin_required
def uploader_page():
    user = current_user()
    return render_template(
        "uploader.html",
        user=user,
        display_phone=display_phone,
        max_upload_mb=MAX_UPLOAD_MB,
        django_configured=bool(os.getenv("DJANGO_API_URL")),
        r2_configured=r2_enabled(),
    )


from bson import ObjectId
from bson.errors import InvalidId
@app.post("/api/admin/upload-video")
@admin_required
def upload_video():
    uploaded = request.files.get("file")
    if not uploaded or not uploaded.filename:
        return jsonify({"ok": False, "error": "Video file сонгоно уу."}), 400

    original_name = os.path.basename(uploaded.filename)
    ext = original_name.rsplit(".", 1)[-1].lower() if "." in original_name else ""
    if ext not in VIDEO_EXTENSIONS:
        return jsonify({
            "ok": False,
            "error": "MP4, MKV, WEBM, MOV, AVI эсвэл M4V файл ашиглана уу."
        }), 400

    title = (request.form.get("title") or "").strip()
    anime_id_raw = (request.form.get("anime_id") or "").strip()
    price_type = (request.form.get("price_type") or "free").strip().lower()
    if price_type not in ALLOWED_PRICE_TYPES:
        price_type = "free"
    print("🐍 File: render_server/app.py | Line: 490 | upload_video ~ anime_id_raw",anime_id_raw)
    episode_raw = (request.form.get("episode_number") or "").strip()
    duration_raw = (request.form.get("duration") or "").strip()
    use_r2_cache = request.form.get("r2_cache") == "1"
    use_disk_segment = request.form.get("disk_segment") == "1"
    try:
        seg_start_min = float(request.form.get("segment_start_min") or SEGMENT_START_SECONDS / 60)
        seg_end_min = float(request.form.get("segment_end_min") or SEGMENT_END_SECONDS / 60)
    except ValueError:
        return jsonify({"ok": False, "error": "Segment минут буруу байна."}), 400

    if not title:
        return jsonify({"ok": False, "error": "Title заавал оруулна."}), 400

    try:
        anime_id = ObjectId(anime_id_raw) if anime_id_raw else None
        episode_number = int(episode_raw) if episode_raw else None
        #duration = float(duration_raw) if duration_raw else None
    except ValueError:
        return jsonify({"ok": False, "error": "Anime / Episode / Duration утга буруу байна."}), 400

    temp_path = None
    try:
        suffix = f".{ext}" if ext else ".mp4"
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as temp:
            temp_path = temp.name
            uploaded.save(temp)

        file_size = os.path.getsize(temp_path)

        duration = get_video_duration(
            temp_path
        )
        print("🐍 File: render_server/app.py | Line: 515 | upload_video ~ duration",duration)
        caption = title + (f" - EP {episode_number}" if episode_number is not None else "")

        telegram_result = upload_video_to_telegram_sync(temp_path, caption=caption)

        # Uploader дээр checkbox сонгосон бол эхний хэсгийг Cloudflare R2-д хадгална
        # (хурдан эхлүүлэх). Сонгоогүй эсвэл алдаа гарвал None → зөвхөн Telegram.
        r2_cache = None
        if use_r2_cache:
            r2_cache = cache_video_head_to_r2(
                temp_path,
                file_size,
                duration,
                telegram_result["channel_id"],
                telegram_result["message_id"],
            )
        else:
            print("[R2] skipped: checkbox унтраалттай")

        # Checkbox сонгосон бол дундах хэсгийг (default 4–10 мин) local диск дээр хадгална
        disk_segment = None
        if use_disk_segment:
            disk_segment = cache_video_segment_to_disk(
                temp_path,
                file_size,
                duration,
                telegram_result["channel_id"],
                telegram_result["message_id"],
                start_sec=seg_start_min * 60,
                end_sec=seg_end_min * 60,
            )
        cloudinary_screenshots = []
        screenshot = get_random_video_screenshot(temp_path, duration)

        cloudinary_screenshot = None

        if screenshot:
            result = upload_image_to_cloudinary(
                screenshot["image_bytes"],
                folder_name="anime_screenshots",
                quality=75
            )
            print("🐍 File: render_server/app.py | Line: 1973 | upload_video ~ result",result)
            '''
            result = upload_image_to_cloudinary(
                avatar_bytes,
                folder_name="avatars",
                image_format="original",
                compress=False,
            )
            '''

            if result:
                cloudinary_screenshot = {
                    "second": screenshot["second"],
                    **result,
                }


        metadata = {
            "anime_id": anime_id,
            "title": title,
            "episode_number": episode_number,
            "price_type" : price_type,
            "telegram_channel_id": telegram_result["channel_id"],
            "telegram_message_id": telegram_result["message_id"],
            "file_name": telegram_result.get("file_name") or original_name,
            "file_size": telegram_result.get("file_size") or file_size,
            "duration": duration,
            "screenshot": cloudinary_screenshot,
            "r2_cache": r2_cache,
            "disk_segment": disk_segment,
            "is_uploaded": True,
        }

        djang = send_video_info_to_mongodb(metadata,videos_collection)
        print("✔️✔️✔️✔️✔️✔️✔️✔️✔️✔️✔️✔️✔️✔️✔️✔️")
        print("SUCCESSFULLY UPLOADED",djang , ' ' ,title )
        print("▶️▶️▶️▶️▶️▶️▶️▶️▶️▶️▶️▶️▶️▶️▶️▶️")
        

        # Upload дууссаны дараа popup-д харуулах хадгалалтын хэмжээ
        total_size = int(metadata["file_size"] or 0)
        r2_bytes = 0
        if r2_cache:
            r2_bytes = int(r2_cache.get("head_bytes") or 0)
            if r2_cache.get("tail_start") is not None:
                r2_bytes += max(0, total_size - int(r2_cache["tail_start"]))
        disk_bytes = 0
        if disk_segment:
            disk_bytes = int(disk_segment["end"]) - int(disk_segment["start"])
        segment_dir_bytes = 0
        try:
            segment_dir_bytes = sum(p.stat().st_size for p in SEGMENT_DIR.glob("*.bin"))
        except OSError:
            pass
        storage = {
            "file_bytes": total_size,
            "r2_requested": use_r2_cache,
            "r2_bytes": r2_bytes,
            "disk_requested": use_disk_segment,
            "disk_bytes": disk_bytes,
            "disk_file": (disk_segment or {}).get("file"),
            "segment_dir_bytes": segment_dir_bytes,
        }

        return jsonify({
            "ok": True,
            "message": "Telegram upload амжилттай.",
            "video": metadata,
            "django": djang,
            "storage": storage,
        }), 201

    except Exception as exc:
        app.logger.exception("Telegram video upload failed")
        return jsonify({"ok": False, "error": str(exc)}), 500
    finally:
        if temp_path:
            try:
                os.remove(temp_path)
            except OSError:
                pass


@app.get("/health")
def health():
    try:
        mongo.cx.admin.command("ping")
        return jsonify({"status": "ok", "database": "mongodb"}), 200
    except Exception as exc:
        return jsonify({"status": "error", "message": str(exc)}), 500


@app.errorhandler(413)
def file_too_large(_):
    if request.path.startswith("/api/admin/upload-video"):
        return jsonify({
            "ok": False,
            "error": f"Video файл хэт том байна. MAX_UPLOAD_MB={MAX_UPLOAD_MB} MB.",
        }), 413
    flash(f"Файл хэт том байна. Max {MAX_UPLOAD_MB}MB.", "danger")
    return redirect(request.referrer or url_for("dashboard"))

ANIME_PAGE_SIZE = 18

def fetch_anime_page(q="", anime_type="", page=1, genre=""):
    query = {"active": True}

    # genre_ids нь ObjectId эсвэл str байж болох тул хоёуланг нь шүүнэ
    if genre and ObjectId.is_valid(genre):
        query["genre_ids"] = {"$in": [ObjectId(genre), genre]}

    if q:
        pattern = {"$regex": re.escape(q), "$options": "i"}
        query["$or"] = [
            {"name": pattern},
            {"name_mn": pattern},
        ]

    if anime_type:
        query["anime_type"] = {
            "$regex": f"^{re.escape(anime_type)}$",
            "$options": "i",
        }

    skip = (page - 1) * ANIME_PAGE_SIZE

    # 1 ширхэг илүү авч, дараагийн хуудас байгаа эсэхийг мэднэ
    docs = list(
        anime_collection.find(query)
        .sort([("created_at", -1), ("_id", -1)])
        .skip(skip)
        .limit(ANIME_PAGE_SIZE + 1)
    )

    has_more = len(docs) > ANIME_PAGE_SIZE
    docs = docs[:ANIME_PAGE_SIZE]

    for anime in docs:
        anime["id"] = str(anime["_id"])

    return docs, has_more
@app.route("/api/anime")
def api_anime():
    q = request.args.get("q", "").strip()[:100]
    anime_type = request.args.get("type", "").strip()[:20]
    genre = request.args.get("genre", "").strip()[:24]

    try:
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        page = 1

    docs, has_more = fetch_anime_page(q, anime_type, page, genre)

    return jsonify({
        "success": True,
        "html": render_template("_anime_cards.html", anime_list=docs),
        "count": len(docs),
        "has_more": has_more,
        "page": page,
    })
@app.route("/")
def home():
    start = time.time()
    user = current_user()

    # ==========================================
    # HOME SLIDES
    # ==========================================

    comments = get_home_comments(limit=50)

    slides = list(
        home_slides_collection.find(
            {
                "active": True
            }
        ).sort(
            [
                ("sequence", 1),
                ("_id", -1),
            ]
        )
    )
    for slide in slides:
        slide["id"] = str(
            slide["_id"]
        )

    anime_list, has_more = fetch_anime_page("", "", 1)

    for anime in anime_list:
        anime["id"] = str(anime["_id"])

    genres = [
        {"id": str(g["_id"]), "name": g.get("name", "")}
        for g in genres_collection.find({}, {"name": 1}).sort("name", 1)
    ]
    # ==========================================
    # LATEST UPLOADED EPISODES — тоо/харагдацыг /admin/bundles-аас удирдана
    # ==========================================
    try:
        latest_settings = get_latest_settings()
    except Exception as e:
        print("[latest settings] failed:", e)
        latest_settings = {"enabled": True, "limit": LATEST_LIMIT_DEFAULT, "layout": "grid"}

    # Идэвхгүй анимэгийн ангиуд доор хасагддаг тул 2 дахин илүү авч, дараа нь таслана
    latest_videos = list(
        videos_collection.find({
            "is_uploaded": True,
            "anime_id": {"$ne": None}
        }).sort("_id", -1).limit(latest_settings["limit"] * 2)
    ) if latest_settings["enabled"] else []
    # latest video-uudiin anime id-nuud (davhardsan ni negeer)
    anime_ids = set()
    for v in latest_videos:
        raw_id = v.get("anime_id")
        if raw_id:
            anime_ids.add(str(raw_id))
    # ObjectId bolgoj hurvuulne (buruu format-iig algasna)
    object_ids = []
    for aid in anime_ids:
        try:
            object_ids.append(ObjectId(aid))
        except Exception:
            pass

    anime_map = {}
    if object_ids:
        anime_map = {
            str(a["_id"]): a
            for a in anime_collection.find({
                "_id": {"$in": object_ids},
                "active": True
            })
        }


    latest_episodes = []

    for video in latest_videos:
        anime = anime_map.get(str(video.get("anime_id")))

        if not anime:
            continue

        screenshot = video.get("screenshot") or {}

        latest_episodes.append({
            "id": str(video["_id"]),
            "anime_id": str(anime["_id"]),
            "anime_name": anime.get("name", ""),
            "image_url": screenshot.get("url") or anime.get("image_url", ""),
            "episode_number": video.get("episode_number"),
            "title": video.get("title", ""),
            "created_at": video["_id"].generation_time,
        })
        if len(latest_episodes) >= latest_settings["limit"]:
            break
    end = time.time()
    print(compute_spend_time(start,end, "home page load"))

    continue_item = None
    user = get_current_user()
    if user:
        try:
            rows = get_continue_watching(user["_id"], limit=1)
            if rows:
                r = rows[0]
                v = videos_collection.find_one(
                    {"_id": _to_query_id(r["video_id"])},
                    {"title": 1, "episode_number": 1, "anime_id": 1})
                if v:
                    a = anime_collection.find_one(
                        {"_id": _to_query_id(str(v.get("anime_id")))},
                        {"name": 1}) or {}
                    dur = r["duration_sec"] or 0
                    continue_item = {
                        "video_id": r["video_id"],
                        "anime_name": a.get("name") or "—",
                        "episode": v.get("episode_number"),
                        "title": v.get("title") or "",
                        "percent": min(100, int(r["current_time_sec"] / dur * 100)) if dur else 0,
                    }
        except Exception as e:
            print("[continue] failed:", e)

    try:
        bundles = get_active_bundles()
    except Exception as e:
        print("[bundles] failed:", e)
        bundles = []

    return render_template(
        "home.html",

        user=user,
        slides=slides,
        anime_list=anime_list,
        has_more=has_more,
        genres=genres,
        continue_item=continue_item,
        latest_episodes=latest_episodes,
        latest_layout=latest_settings["layout"],
        bundles=bundles,
        comments=comments,
        display_phone=display_phone,

        is_admin_user=(
            is_admin(user)
            if user
            else False
        ),
    )

@app.route("/api/home/comments", methods=["POST"])
def create_home_comment():
    user = get_current_user()
    data = request.get_json(silent=True) or {}

    content = data.get("content", "")

    if not isinstance(content, str):
        return jsonify({
            "success": False,
            "message": "Сэтгэгдэл буруу байна."
        }), 400

    content = content.strip()

    if not content or len(content) > 1000:
        return jsonify({
            "success": False,
            "message": "Сэтгэгдэл 1-1000 тэмдэгттэй байна."
        }), 400
    avatar_url = (
        user.get("avatar_url")
        if user
        else get_random_anonymous_avatar()
    )

    comment = {
        "user_id": user["_id"] if user else None,
        "nickname": (user.get("nickname") or "User") if user else "Anonymous",
        "content": content,
        "active": True,
        "avatar_url": avatar_url,
        "created_at": datetime.now(timezone.utc),
    }

    add_home_comment(
        user_id=user["_id"] if user else None,
        nickname=(user.get("nickname") or "User") if user else "Anonymous",
        content=content,
        avatar_url=avatar_url,
    )

    return jsonify({
        "success": True,
        "message": "Сэтгэгдэл амжилттай нэмэгдлээ."
    })

@app.route("/anime/<anime_id>")
def anime_detail(anime_id):
    # Нэвтрээгүй хэрэглэгч (болон Googlebot) ч харж болно — SEO-д индекслэгдэнэ.
    # Үзэх (/watch) болон төлбөр (/payment) л нэвтрэлт шаардана.
    current = get_current_user()
    user_id = current.get('_id') if current else None
    if not ObjectId.is_valid(anime_id):
        abort(404)

    anime_object_id = ObjectId(anime_id)

    anime = anime_collection.find_one({
        "_id": anime_object_id,
        "active": True,
    })

    if not anime:
        abort(404)

    anime["id"] = str(anime["_id"])

    videos = list(
        videos_collection.find(
            {
                "anime_id": anime_object_id,
            
            }
        ).sort(
            "episode_number",
            1
        )
    )
    genre_ids = anime.get(
        "genre_ids",
        []
    )
    video_list = []
    genres = []

    if genre_ids:

        genres = list(
            genres_collection.find(
                {
                    "_id": {
                        "$in": genre_ids
                    }
                }
            ).sort(
                "name",
                1
            )
        )

        for genre in genres:
            genre["id"] = str(
                genre["_id"]
            )


    anime["genres"] = genres
    paid_ids = get_paid_video_ids(user_id, videos)
    # ?preview=user — admin энгийн хэрэглэгчийн харагдацаар (түгжээ, төлбөрийн цонх) шалгана
    user_is_admin = is_admin(current) and request.args.get("preview") != "user"

    for v in videos:
        price_type = v.get("price_type", "free")
        is_paid = str(v["_id"]) in paid_ids

        # Admin бол түгжээгүй харагдана
        locked = price_type != "free" and not is_paid and not user_is_admin


        video_list.append({
            "id": str(v["_id"]),
            "title": v.get("title", ""),
            "episode_number": v.get("episode_number", ""),
            "price_type": price_type,
            "price": video_price(v),
            "is_paid": is_paid,
            "locked": locked,
        })
    fav = is_favorite(user_id, anime["id"]) if user_id else False
    return render_template(
        "anime_detail.html",
        anime=anime,
        is_favorite=fav,
        videos=video_list,
        rental_days=RENTAL_DAYS,
        admin_view=user_is_admin,
        is_admin_user=is_admin(current),
    )
@app.post("/payment/create/<video_id>")
def payment(video_id):
    # Бүх хариу JSON — browser талын fetch() үргэлж уншиж чадна
    user_id = session.get("user_id")
    if not user_id:
        return jsonify({"error": "Нэвтэрч орно уу."}), 401

    if not ObjectId.is_valid(video_id):
        return jsonify({"error": "Анги олдсонгүй."}), 404
    video = videos_collection.find_one({"_id": ObjectId(video_id)})
    if not video:
        return jsonify({"error": "Анги олдсонгүй."}), 404

    amount = video_price(video)
    if amount <= 0:
        return jsonify({"error": "Энэ анги үнэгүй."}), 400

    # Идэвхтэй багцад багтсан анги — төлбөргүй
    if str(video.get("price_type") or "free").lower() in plan_covered_types(user_id):
        return jsonify({"status": "paid", "video_id": str(video_id)}), 200

    # Аль хэдийн авсан бол дахин нэхэмжлэх үүсгэхгүй
    active = find_active_purchase(user_id, video_id)
    if active:
        extend_session_for_purchase(active["_id"])   # өмнө нь тооцогдсон бол юу ч хийхгүй
        return jsonify({"status": "paid", "video_id": str(video_id)}), 200

    pending = purchases_collection.find_one({
        "user_id": {"$in": _id_variants(user_id)},
        "video_id": {"$in": _id_variants(video_id)},
        "status": "pending",
    })

    provider = str(request.args.get("provider")
                   or (request.get_json(silent=True) or {}).get("provider")
                   or "paylink").lower()
    if provider not in ("paylink", "qpay"):
        return jsonify({"error": "Төлбөрийн хэлбэр буруу."}), 400

    # Өмнөх нэхэмжлэхийг аль хэдийн төлсөн байж магадгүй — дарж бичихээс өмнө шалгана
    old_invid = (pending or {}).get("payment_id")
    old_provider = (pending or {}).get("provider") or "paylink"
    old_status = invoice_status(pending) if old_invid else None
    if old_status == "paid":
        mark_purchase_paid(pending["_id"])
        extend_session_for_purchase(pending["_id"])
        return jsonify({"status": "paid", "video_id": str(video_id)}), 200

    fields, out, err = create_invoice(amount, provider)
    if err:
        return jsonify({"error": err}), 502
    store_invoice(pending, fields, provider, old_invid, old_provider, old_status,
                  {"user_id": user_id, "video_id": str(video_id)})
    return jsonify(out), 200


def create_invoice(amount, provider):
    """
    Paylink / verify.mn QPay нэхэмжлэх үүсгэнэ.
    Буцаах: (purchase-д хадгалах fields, browser-т өгөх out, алдааны текст эсвэл None)
    """
    chars = "ABCDEF123456789"
    msg = 'Нэхэмжлэх: ' + "".join(secrets.choice(chars) for _ in range(6))

    fields = {
        "amount": amount,
        "provider": provider,
        "msg": msg,
        "status": "pending",
        "created_at": datetime.now(timezone.utc),
    }
    out = {"payment_id": msg, "provider": provider}

    if provider == "qpay":
        idem_key = next_idempotency_key()
        try:
            code, data = create_invoice_verify(amount, msg, idem_key)
        except Exception as e:
            print("❌ verify.mn QPay create error:", e)
            return None, None, "QPay-тэй холбогдож чадсангүй. Дахин оролдоно уу."

        body = _verify_body(data)
        invoice_id = body.get("id") or body.get("invoice_id") or body.get("invoiceId")
        print("[QPAY CREATE]", code, idem_key, data)
        if code not in (200, 201) or not invoice_id:
            return None, None, "QPay нэхэмжлэх үүсгэхэд алдаа гарлаа."

        urls = []
        for u in body.get("urls") or body.get("deeplinks") or []:
            if isinstance(u, dict) and u.get("link"):
                urls.append({
                    "name": u.get("description") or u.get("name") or "",
                    "logo": u.get("logo") or "",
                    "link": u["link"],
                })
        fields.update({"payment_id": str(invoice_id), "idempotency_key": idem_key})
        out.update({
            "qr_image": body.get("qr_image") or body.get("qrImage") or "",
            "qr_text": body.get("qr_text") or body.get("qrText") or "",
            "short_url": (body.get("qPay_shortUrl") or body.get("short_url")
                          or body.get("shortUrl") or body.get("payment_url") or ""),
            "urls": urls,
        })
    else:
        try:
            result = create_invoice_paylink(amount, msg)
        except Exception as e:
            print("❌ Paylink create error:", e)
            return None, None, "Paylink-тэй холбогдож чадсангүй. Дахин оролдоно уу."

        if result.get("response_code") != "RC000000":
            return None, None, "Paylink нэхэмжлэх үүсгэхэд алдаа гарлаа."

        resp = result.get("response") or {}
        payment_link = resp.get("payment_link")
        if not payment_link:
            return None, None, "Paylink төлбөрийн холбоос олдсонгүй."
        fields["payment_id"] = resp.get("invid")   # Paylink invoice id
        out["payment_link"] = payment_link

    return fields, out, None


def store_invoice(pending, fields, provider, old_invid, old_provider, old_status, new_doc):
    """Шинэ нэхэмжлэхийг pending бичлэгт шинэчилнэ, байхгүй бол new_doc-оор үүсгэнэ."""
    if pending:
        # Шинэ нэхэмжлэхээр шинэчилнэ — хуучин msg-ээр шалгаад 404 авахаас сэргийлнэ
        purchases_collection.update_one(
            {"_id": pending["_id"]},
            {"$set": fields, "$unset": {"cancel_retry_at": "", "idempotency_key": ""}
             if provider == "paylink" else {"cancel_retry_at": ""}},
        )
        # Хуучин Paylink нэхэмжлэх pending хэвээр байвал цуцална
        # (canceled/expired бол дахин цуцлах шаардлагагүй; QPay-д цуцлах API байхгүй)
        if old_invid and old_provider == "paylink" and old_status == "pending":
            paylink_cancel_invoice(old_invid)
    else:
        purchases_collection.insert_one({**new_doc, **fields})


@app.post("/plan/create/<plan>")
def plan_create(plan):
    """Сарын багцын нэхэмжлэх үүсгэнэ. Шалгалт нь /payment/check/<msg>-ээр явна."""
    user_id = session.get("user_id")
    if not user_id:
        return jsonify({"error": "Нэвтэрч орно уу."}), 401

    p = PLANS.get(plan)
    if not p:
        return jsonify({"error": "Багц олдсонгүй."}), 404
    if not p["enabled"]:
        return jsonify({"error": f"{p['name']} багц одоогоор идэвхгүй байна."}), 400

    provider = str(request.args.get("provider") or "paylink").lower()
    if provider not in ("paylink", "qpay"):
        return jsonify({"error": "Төлбөрийн хэлбэр буруу."}), 400

    pending = purchases_collection.find_one({
        "user_id": {"$in": _id_variants(user_id)},
        "kind": "plan",
        "plan": plan,
        "status": "pending",
    })
    old_invid = (pending or {}).get("payment_id")
    old_provider = (pending or {}).get("provider") or "paylink"
    old_status = invoice_status(pending) if old_invid else None
    if old_status == "paid":
        mark_purchase_paid(pending["_id"])
        extend_session_for_purchase(pending["_id"])
        return jsonify({"status": "paid", "kind": "plan", "plan": plan}), 200

    fields, out, err = create_invoice(plan_price(plan), provider)
    if err:
        return jsonify({"error": err}), 502
    store_invoice(pending, fields, provider, old_invid, old_provider, old_status, {
        "user_id": user_id,
        "kind": "plan",
        "plan": plan,
        # video_id-гүй бичлэг (user_id, video_id) индекстэй мөргөлдөхгүйн тулд давтагдашгүй утга
        "video_id": f"plan:{plan}:{secrets.token_hex(6)}",
    })
    return jsonify(out), 200
@app.get("/api/comments")
def api_comments_list():
    video_id = request.args.get("video_id", "")
    limit = request.args.get("limit", 20, type=int)
    offset = request.args.get("offset", 0, type=int)
    items = attach_user_info(get_comments(video_id, limit, offset))
 
    return jsonify({"total": count_comments(video_id), "items": items})

@app.post("/api/comments")
def api_comments_add():
    user_id = session.get("user_id")           # өөрийн session түлхүүрээр солино
    if not user_id:
        return jsonify({"error": "unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    try:
        cid = add_comment(user_id, data.get("video_id", ""), data.get("comment", ""))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    item = {
        "id": cid, "user_id": user_id,
        "comment": data["comment"].strip(),
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    return jsonify(attach_user_info([item])[0])

@app.get("/api/ratings")
def api_ratings_get():
    video_id = request.args.get("video_id", "")
    return jsonify(get_ratings(video_id, session.get("user_id")))


@app.post("/api/ratings")
def api_ratings_set():
    user_id = session.get("user_id")
    if not user_id:
        return jsonify({"error": "unauthorized"}), 401
    d = request.get_json(silent=True) or {}
    try:
        set_rating(user_id, d.get("video_id", ""), d.get("kind", ""), d.get("score", 0))
    except (ValueError, TypeError) as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(get_ratings(d["video_id"], user_id))

@app.route("/payment/check/<msg>", methods=["GET"])
def check_payment(msg):
    user_id = session.get("user_id")
    if not user_id:
        return jsonify({"error": "Нэвтрээгүй байна"}), 401

    purchase = purchases_collection.find_one({
        "user_id": {"$in": _id_variants(user_id)},
        "msg": msg
    })
    if not purchase:
        return jsonify({"error": "Төлбөр олдсонгүй"}), 404

    def paid_response():
        if purchase.get("kind") == "plan":
            return jsonify({"status": "paid", "kind": "plan", "plan": purchase.get("plan")})
        return jsonify({"status": "paid", "video_id": str(purchase["video_id"])})

    if purchase.get("status") == "paid":
        # Background-аар (цуцлах шалгалт г.м.) paid болсон бол энд сунгана
        extend_session_for_purchase(purchase["_id"])
        return paid_response()

    if purchase.get("status") != "pending":
        return jsonify({"status": purchase.get("status")})

    payment_id = purchase.get("payment_id")
    if not payment_id:
        return jsonify({"error": "Payment ID олдсонгүй"}), 400

    pl_status = invoice_status(purchase)
    if pl_status is None:
        return jsonify({"error": "Төлбөр шалгахад алдаа гарлаа"}), 502

    if pl_status == "paid":
        mark_purchase_paid(purchase["_id"])
        extend_session_for_purchase(purchase["_id"])
        return paid_response()

    # Paylink талдаа цуцлагдсан / хугацаа дууссан — browser-ийн шалгалтыг зогсооно
    if pl_status in PAYLINK_CLOSED_STATUSES:
        purchases_collection.update_one(
            {"_id": purchase["_id"], "status": "pending"},
            {"$set": {"status": "cancelled", "cancelled_at": datetime.now(timezone.utc),
                      "paylink_status": pl_status}},
        )
        return jsonify({"status": "cancelled"})

    return jsonify({"status": "pending"})


def position_ok(user_id, start, file_size, duration):
    bitrate = file_size / duration
    req_sec = start / bitrate
    pos = 0
    for i in range(6):
        u = users_collection.find_one({"_id": user_id}, {"playback": 1})
        p = (u or {}).get("playback") or {}
        pos = p.get("pos", 0)
        if not p.get("paused", True):
            pos += time.time() - p.get("pos_at", time.time())
        # Байт→секунд нь дундаж bitrate-аар тооцогддог тул VBR видеонд
        # байрлал урагшлах тусам алдаа өсдөг — хүлцлийг pos-той пропорциональ болгоно.
        slack = pos * VBR_SLACK
        lo, hi = pos - BEHIND - slack, pos + AHEAD + slack
        ok = lo <= req_sec <= hi
        print(f"[POS CHECK] try={i} req={req_sec:.1f}s pos={pos:.1f}s "
              f"range=[{lo:.1f}, {hi:.1f}] ok={ok}")
        if ok:
            return True
        time.sleep(0.5)
    return False

@app.get("/stream/<video_id>")
@login_required
def stream_video(video_id):
    if not ObjectId.is_valid(video_id):
        abort(404)
    user = get_current_user()
    if not user:
        abort(401)
    pb = user.get("playback") or {}
    tok = request.args.get("t", "")

    if str(pb.get("video_id")) != str(video_id):
        print("❌❌ Яг одоо үзэж буй анги мөн эсэх")
        abort(403)

    # 2) Токен таарч байгаа эсэх
    if not secrets.compare_digest(str(pb.get("token", "")).encode(), tok.encode()):
        print("❌❌ token invalid")
        abort(403)

    # 3) Хуудас нээлттэй байгаа эсэх (heartbeat)
    if time.time() - pb.get("last_seen", 0) > ACTIVE_TTL:
        print("❌❌ Хуудас нээлттэй биш байна")
        abort(403)


    video = videos_collection.find_one({
        "_id": ObjectId(video_id),
        "is_uploaded": True,
    })
    
    if not video:
        abort(404)

    # Admin хэрэглэгч төлбөргүй үзнэ
    if video.get('price_type', 'free') != 'free' and not is_admin(user):
        # str / ObjectId хоёуланг нь, хугацаа нь дуусаагүй paid бичлэгийг хайна
        if not has_video_access(user["_id"], video):
            print("❌❌ видеог худалдаж аваагүй байна")
            abort(404)


    channel_id = int(video["telegram_channel_id"])
    message_id = int(video["telegram_message_id"])
    file_size = int(video.get("file_size") or 0)

    if file_size <= 0:
        abort(404)

    file_name = video.get("file_name", "")
    mime_type = mimetypes.guess_type(file_name)[0] or "video/mp4"

    # =====================================================
    # CACHE VALIDATOR
    # =====================================================
    etag = f'"{message_id}-{file_size}"'

    range_header = request.headers.get("Range")

    if not range_header:
        if request.headers.get("If-None-Match") == etag:
            return Response(
                status=304,
                headers={
                    "ETag": etag,
                    "Cache-Control": "private, max-age=86400",
                },
            )
        # Range-гүй хүсэлтэд бүтэн видеог 200-аар өгөхгүй (IDM гэх мэт эхний
        # хүсэлтээ Range-гүй явуулдаг) — bytes=0- гэж үзэж 206 + хэмжээний хязгаартай өгнө.
        range_header = "bytes=0-"

    # =====================================================
    # RANGE
    # =====================================================
    start = 0
    end = file_size - 1
    status = 200

    if range_header:
        match = re.match(r"bytes=(\d*)-(\d*)", range_header)

        if not match:
            return Response(
                status=416,
                headers={"Content-Range": f"bytes */{file_size}"},
            )

        start_text = match.group(1)
        end_text = match.group(2)

        if start_text:
            start = int(start_text)

        if end_text:
            requested_end = min(int(end_text), file_size - 1)
        else:
            requested_end = file_size - 1

        # Vercel дээр нэг invocation-аар бүх видеог stream хийхгүй.
        # Нэг request-д хамгийн ихдээ 8 MB өгнө.
        end = min(
            requested_end,
            start + VERCEL_RANGE_SIZE - 1,
            file_size - 1,
        )

        if start >= file_size or start > end:
            return Response(
                status=416,
                headers={"Content-Range": f"bytes */{file_size}"},
            )

        status = 206

    # Шинэ видеонуудын эхний хэсэг (болон faststart биш бол төгсгөл) R2-д байна.
    # Head-ийн хил давсан range-ийг хил дээр нь таслана.
    r2_plan = r2_plan_range(video.get("r2_cache"), start, end) if status == 206 else None
    if r2_plan:
        end = r2_plan[3]

    # Head-ийн араас prefetch хийсэн хэсэг санах ойд байвал шууд түүнийг өгнө
    # (R2 → Telegram шилжилтийн гацалтыг арилгана).
    prefetched = None
    prefetch_src = "PREFETCH"
    # Upload үед local диск дээр хадгалсан хэсэг (default 4–10 мин) — байвал түүнээс
    if status == 206 and not r2_plan and video.get("disk_segment"):
        prefetched = disk_segment_get(video.get("disk_segment"), start, end)
        if prefetched:
            prefetched, end = prefetched
            prefetch_src = "DISK SEGMENT"
    if status == 206 and not r2_plan and not prefetched and video.get("r2_cache"):
        prefetched = telegram_prefetch_get(channel_id, message_id, start, end)
        if prefetched:
            prefetched, end = prefetched

    content_length = end - start + 1

   
    duration = float(video.get("duration") or 0)
    # R2 head-ээс өгч буй range-ийг байрлалаар шалгахгүй: resume хийх үед browser
    # эхнээсээ buffer-лэсээр байхад pos аль хэдийн урагшилсан байдаг тул
    # position_ok 3 сек гацаж, strike авдаг. R2 head нь Telegram зардалгүй.
    if duration > 0 and HEAD < start < file_size - TAIL and not r2_plan:
        if not position_ok(user["_id"], start, file_size, duration):
            now = time.time()
            h = [t for t in STRIKES.get(tok, []) if now - t < 30] + [now]
            STRIKES[tok] = h

            print("[STREAM OUT_OF_POSITION]", tok[:6], f"start={start:,} req={start / (file_size / duration):.1f}s strikes={len(h)}")
            if len(h) >= STRIKE_LIMIT:
                STRIKES.pop(tok, None)
                users_collection.update_one({"_id": user["_id"]}, {"$unset": {"playback": ""}})
                return jsonify(error="revoked"), 403
            return jsonify(error="out_of_position"), 403
    if duration > 0:
        bytes_per_second = file_size / duration
        range_seconds = content_length / bytes_per_second

        print(
            f"[STREAM] Range={range_header} "
            f"bytes={content_length:,} "
            f"~{range_seconds:.2f}s "
            f"start={start:,} end={end:,}"
        )
    else:
        print(
            f"[STREAM] Range={range_header} "
            f"bytes={content_length:,} "
            f"start={start:,} end={500:,}"
        )
    # =====================================================
    # RESPONSE HEADERS
    # =====================================================
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(content_length),
        "Cache-Control": "private, max-age=86400",
        "ETag": etag,
        "X-Accel-Buffering": "no",
    }

    if status == 206:
        headers["Content-Range"] = (
            f"bytes {start}-{end}/{file_size}"
        )
    rate = check_rate(tok)
    if rate == RATE_REVOKE:
        print("[STREAM BLOCK] rate revoke", tok[:6])
        revoke_token(tok)
        return jsonify(error="revoked"), 403
    if rate == RATE_SLOW:
        print("[STREAM SLOW] rate", tok[:6])
        return jsonify(error="too_many_requests"), 429, {"Retry-After": "2"}

    if r2_plan:
        key, obj_start, obj_end, _ = r2_plan
        r2_body = r2_open_range(key, obj_start, obj_end)
        if r2_body is not None:
            print(f"[STREAM R2] {key} bytes={obj_start}-{obj_end}")
            head_bytes = int((video.get("r2_cache") or {}).get("head_bytes") or 0)
            if key.endswith("_head") and 0 < head_bytes < file_size:
                telegram_prefetch_start(channel_id, message_id, head_bytes)
            return Response(
                stream_with_context(r2_body),
                status=status,
                headers=headers,
                content_type=mime_type,
                direct_passthrough=True,
            )
        # R2 нээгдээгүй бол доорх Telegram stream ижил [start, end]-ийг өгнө.

    if prefetched:
        if duration > 0:
            bps = file_size / duration
            print(
                f"[STREAM {prefetch_src}] дискээс уншиж байна | "
                f"bytes={start:,}-{end:,} ≈ {int(start / bps // 60)}:{start / bps % 60:04.1f}"
                f" – {int(end / bps // 60)}:{end / bps % 60:04.1f}"
            )
        else:
            print(f"[STREAM {prefetch_src}] дискээс уншиж байна | bytes={start:,}-{end:,}")
        return Response(
            stream_with_context(prefetched),
            status=status,
            headers=headers,
            content_type=mime_type,
            direct_passthrough=True,
        )

    return Response(
        stream_with_context(
            telegram_range_stream(
                channel_id=channel_id,
                message_id=message_id,
                start=start,
                end=end,
            )
        ),
        status=status,
        headers=headers,
        content_type=mime_type,
        direct_passthrough=True,
    )

 ## * END STREAM CODE <<<<<<<<<<<<<<<<<<<<<<<<<<
TYPE_CHOICES = [
    ("tv", "TV"),
    ("movie", "Movie"),
    ('series' , 'TV Series'),
    ("ova", "OVA"),
    ("ona", "ONA"),
    ("special", "Special"),
    ("music", "Music"),
]


STATUS_CHOICES = [
    ("finished", "Finished Airing"),
    ("airing", "Currently Airing"),
    ("not_yet_aired", "Not Yet Aired"),
]


def parse_date(value):
    if not value:
        return None

    return datetime.strptime(
        value,
        "%Y-%m-%d"
    )
@app.route("/api/admin/anime", methods=["GET"])
def api_admin_anime():
    try:

        anime_list = anime_collection.find(
            {}
        ).sort(
            "created_at",
            -1
        )

        results = [
            serialize_anime(anime)
            for anime in anime_list
        ]

        return jsonify({
            "ok": True,
            "results": results,
        })

    except Exception as e:

        return jsonify({
            "ok": False,
            "error": str(e),
        }), 500
@app.route(
    "/api/admin/anime/image-upload",
    methods=["POST"],
)
def anime_image_upload():

    try:

        file = request.files.get("image")

        if not file:
            return jsonify({
                "ok": False,
                "error": "Зураг сонгоогүй байна.",
            }), 400

        upload_result = cloudinary.uploader.upload(
            file,
            folder="anime/posters",
            resource_type="image",

            transformation=[
                {
                    "quality": "auto",
                    "fetch_format": "auto",
                }
            ],
        )

        return jsonify({
            "ok": True,
            "image_url": upload_result.get(
                "secure_url"
            ),
            "public_id": upload_result.get(
                "public_id"
            ),
        })

    except Exception as e:

        return jsonify({
            "ok": False,
            "error": str(e),
        }), 500

# =========================================================
# PAGE
# =========================================================
def prepare_genre_ids(values):

    if not isinstance(values, list):
        return []

    object_ids = []

    for value in values:

        if not ObjectId.is_valid(value):
            continue

        genre_id = ObjectId(value)

        if genre_id not in object_ids:
            object_ids.append(
                genre_id
            )

    if not object_ids:
        return []

    # DB дээр үнэхээр байгаа genre-үүдийг л авна
    valid_genres = genres_collection.find(
        {
            "_id": {
                "$in": object_ids
            }
        },
        {
            "_id": 1
        }
    )

    return [
        genre["_id"]
        for genre in valid_genres
    ]
@app.route("/anime/create")
def anime_create_page():

    genres = list(
        genres_collection.find(
            {}
        ).sort(
            "name",
            1
        )
    )

    for genre in genres:
        genre["id"] = str(
            genre["_id"]
        )

    return render_template(
        "anime_create.html",
        genres=genres,
    )

def prepare_related_anime_ids(values, current_id=None):
    if not isinstance(values, list):
        raise ValueError("related_anime_ids нь жагсаалт байх ёстой.")

    result = []
    seen = set()
    current_id = str(current_id) if current_id else None

    for value in values:
        value = str(value).strip()

        if not ObjectId.is_valid(value):
            raise ValueError(f"Anime ID буруу байна: {value}")

        value = str(ObjectId(value))

        if value == current_id or value in seen:
            continue

        seen.add(value)
        result.append(value)

    if result:
        existing_ids = {
            str(item["_id"])
            for item in anime_collection.find(
                {"_id": {"$in": [ObjectId(value) for value in result]}},
                {"_id": 1},
            )
        }

        if any(value not in existing_ids for value in result):
            raise ValueError("Сонгосон холбоотой анимэ олдсонгүй.")

    return result
@app.route(
    "/api/admin/anime/create",
    methods=["POST"],
)
def api_anime_create():

    try:

        data = request.get_json() or {}

        name = (
            data.get("name") or ""
        ).strip()
        
        if not name:
            return jsonify({
                "ok": False,
                "error": "Anime нэр заавал оруулна.",
            }), 400

        episodes = data.get("episodes")

        if episodes in ["", None]:
            episodes = None
        else:
            episodes = int(episodes)

        now = datetime.now(timezone.utc)
        genre_ids = prepare_genre_ids(
            data.get(
                "genre_ids",
                []
            )
        )
        anime_data = {

            "name": name,
            "name_mn": (data.get("name_mn") or "").strip(),
            "description": (
                data.get("description") or ""
            ).strip(),

            "active": bool(
                data.get("active", True)
            ),
            "genre_ids": genre_ids,
            "anime_type": data.get(
                "anime_type",
                "tv"
            ),
            "related_anime_ids" : prepare_related_anime_ids(
                data.get("related_anime_ids", [])
            ),
            "episodes": episodes,
            "price_type": clean_choice(
                data.get("price_type"), ALLOWED_PRICE_TYPES, "free"
            ),
            "age_rating": clean_choice(
                data.get("age_rating"), ALLOWED_AGE_RATINGS, "all"
            ),
            "country": clean_choice(
                data.get("country"), ALLOWED_COUNTRIES, "japan"
            ),
            "status": data.get(
                "status",
                "finished"
            ),

            "aired_from": parse_date(
                data.get("aired_from")
            ),

            "aired_to": parse_date(
                data.get("aired_to")
            ),

            "premiered": (
                data.get("premiered") or ""
            ).strip(),

            "broadcast": (
                data.get("broadcast") or ""
            ).strip(),

            "producers": (
                data.get("producers") or ""
            ).strip(),

            "writers": (
                data.get("writers") or ""
            ).strip(),

            "licensors": (
                data.get("licensors") or ""
            ).strip(),

            "studios": (
                data.get("studios") or ""
            ).strip(),

            "image_url": (
                data.get("image_url") or ""
            ).strip(),

            "image_public_id": (
                data.get("image_public_id") or ""
            ).strip(),

            "created_at": now,
            "updated_at": now,
        }

        result = anime_collection.insert_one(
            anime_data
        )

        return jsonify({
            "ok": True,
            "id": str(result.inserted_id),
            "message": "Anime амжилттай бүртгэгдлээ.",
        })

    except Exception as e:

        return jsonify({
            "ok": False,
            "error": str(e),
        }), 500


# =========================================================
# UPDATE
# =========================================================

@app.route(
    "/api/admin/anime/<anime_id>",
    methods=["PUT"],
)
def api_anime_update(anime_id):

    try:

        if not ObjectId.is_valid(anime_id):
            return jsonify({
                "ok": False,
                "error": "Anime ID буруу байна.",
            }), 400

        anime = anime_collection.find_one({
            "_id": ObjectId(anime_id)
        })

        if not anime:
            return jsonify({
                "ok": False,
                "error": "Anime олдсонгүй.",
            }), 404

        data = request.get_json() or {}

        episodes = data.get("episodes")
        genre_ids = prepare_genre_ids(
            data.get(
                "genre_ids",
                []
            )
        )
        if episodes in ["", None]:
            episodes = None
        else:
            episodes = int(episodes)

        # -----------------------------------------
        # зураг солигдсон бол хуучныг Cloudinary-с устгах
        # -----------------------------------------

        new_public_id = (
            data.get("image_public_id")
            or ""
        ).strip()

        old_public_id = anime.get(
            "image_public_id",
            ""
        )

        if (
            new_public_id
            and old_public_id
            and new_public_id != old_public_id
        ):
            try:
                cloudinary.uploader.destroy(
                    old_public_id
                )
            except Exception as image_error:
                print(
                    "Old image delete error:",
                    image_error
                )
        print(">>>> " , data.get("related_anime_ids"))
        update_data = {

            "name": (
                data.get("name") or ""
            ).strip(),
            "name_mn": data.get("name_mn", ""),
            "price_type": clean_choice(
                data.get("price_type", anime.get("price_type")),
                ALLOWED_PRICE_TYPES,
                "free",
            ),

            "age_rating": clean_choice(
                data.get("age_rating", anime.get("age_rating")),
                ALLOWED_AGE_RATINGS,
                "all",
            ),

            "country": clean_choice(
                data.get("country", anime.get("country")),
                ALLOWED_COUNTRIES,
                "japan",
            ),
            "related_anime_ids": [
                str(value)
                for value in data.get("related_anime_ids", [])
            ],
            "description": (
                data.get("description") or ""
            ).strip(),

            "active": bool(
                data.get("active", True)
            ),

            "anime_type": data.get(
                "anime_type",
                "tv"
            ),

            "episodes": episodes,

            "status": data.get(
                "status",
                "finished"
            ),  
            "genre_ids": genre_ids,
            "aired_from": parse_date(
                data.get("aired_from")
            ),

            "aired_to": parse_date(
                data.get("aired_to")
            ),

            "premiered": (
                data.get("premiered") or ""
            ).strip(),

            "broadcast": (
                data.get("broadcast") or ""
            ).strip(),

            "producers": (
                data.get("producers") or ""
            ).strip(),

            "writers": (
                data.get("writers") or ""
            ).strip(),

            "licensors": (
                data.get("licensors") or ""
            ).strip(),

            "studios": (
                data.get("studios") or ""
            ).strip(),

            "image_url": (
                data.get("image_url") or ""
            ).strip(),

            "image_public_id": new_public_id,

            "updated_at":
                datetime.now(timezone.utc),
        }
               
        anime_collection.update_one(
            {
                "_id": ObjectId(anime_id)
            },
            {
                "$set": update_data
            }
        )

        return jsonify({
            "ok": True,
            "message": "Anime мэдээлэл шинэчлэгдлээ.",
        })

    except Exception as e:

        return jsonify({
            "ok": False,
            "error": str(e),
        }), 500


# =========================================================
# DELETE
# =========================================================

@app.route(
    "/api/admin/anime/<anime_id>",
    methods=["DELETE"],
)
def api_anime_delete(anime_id):

    try:

        if not ObjectId.is_valid(anime_id):
            return jsonify({
                "ok": False,
                "error": "Anime ID буруу байна.",
            }), 400

        anime_object_id = ObjectId(
            anime_id
        )

        anime = anime_collection.find_one({
            "_id": anime_object_id
        })

        if not anime:
            return jsonify({
                "ok": False,
                "error": "Anime олдсонгүй.",
            }), 404

        # Энэ anime дээр video байгаа эсэх
        video_count = videos_collection.count_documents({
            "anime_id": anime_object_id
        })

        if video_count > 0:
            return jsonify({
                "ok": False,
                "error": (
                    f"Энэ Anime дээр {video_count} video байна. "
                    "Video-уудаа эхлээд устгана уу."
                ),
            }), 409

        public_id = anime.get(
            "image_public_id"
        )

        if public_id:
            try:
                cloudinary.uploader.destroy(
                    public_id
                )
            except Exception as image_error:
                print(
                    "Cloudinary delete error:",
                    image_error
                )

        anime_collection.delete_one({
            "_id": anime_object_id
        })

        return jsonify({
            "ok": True,
            "message": "Anime устгагдлаа.",
        })

    except Exception as e:

        return jsonify({
            "ok": False,
            "error": str(e),
        }), 500


@app.route("/admin/genre/create", methods=["POST"])
@admin_required
def create_genre():

    name = str(
        request.form.get("name")
        or ""
    ).strip()

    if not name:
        return jsonify({
            "success": False,
            "message": "Genre нэр оруулна уу."
        }), 400

    try:

        result = genres_collection.insert_one({
            "name": name,
            "created_at": utcnow(),
        })

        return jsonify({
            "success": True,
            "id": str(result.inserted_id),
            "name": name,
        })

    except DuplicateKeyError:

        return jsonify({
            "success": False,
            "message": "Энэ genre аль хэдийн байна."
        }), 409

def get_video_query(video_id):
    """
    _id нь ObjectId, int, string аль нь байсан
    боломжийн хэмжээнд олно.
    """
    queries = [
        {"_id": video_id},
    ]

    if ObjectId.is_valid(video_id):
        queries.append({
            "_id": ObjectId(video_id),
        })

    try:
        numeric_id = int(video_id)

        queries.append({
            "_id": numeric_id,
        })

        queries.append({
            "id": numeric_id,
        })

    except (ValueError, TypeError):
        pass

    return {
        "$or": queries,
    }


# =========================================================
# VIDEO MANAGEMENT PAGE
# =========================================================

@app.route("/admin/videos")
@admin_required
def admin_videos_page():

    # Хэрэв admin session шалгадаг бол эндээ оруулна
    # if "user_name" not in session:
    #     return redirect("/login")

    return render_template(
        "admin_videos.html"
    )


# =========================================================
# GET VIDEOS
# =========================================================

@app.route(
    "/api/admin/videos",
    methods=["GET"],
)
@admin_required
def admin_get_videos():

    # Хуудаслалт: ?page=1&per_page=100
    try:
        per_page = int(request.args.get("per_page", 100))
    except (TypeError, ValueError):
        per_page = 100
    per_page = max(1, min(per_page, 500))

    try:
        page = int(request.args.get("page", 1))
    except (TypeError, ValueError):
        page = 1

    # ?anime_id=... — зөвхөн тухайн киноны бичлэгүүд (anime_id str/ObjectId аль алинаар)
    anime_id = (request.args.get("anime_id") or "").strip()
    query, sort, anime_info = {}, [("created_at", -1), ("_id", -1)], None
    if anime_id:
        if not ObjectId.is_valid(anime_id):
            return jsonify({"success": False, "message": "anime_id буруу байна."}), 400
        query = {"anime_id": {"$in": [anime_id, ObjectId(anime_id)]}}
        sort = [("episode_number", 1), ("created_at", 1), ("_id", 1)]   # 1-р ангиас эхэлнэ
        a = anime_collection.find_one({"_id": ObjectId(anime_id)}, {"name": 1, "name_mn": 1})
        anime_info = {"id": anime_id, "name": (a or {}).get("name", ""),
                      "name_mn": (a or {}).get("name_mn", "")}

    total = videos_collection.count_documents(query)
    pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(page, pages))

    videos = list(
        videos_collection.find(query)
        .sort(sort)  # шүүлтгүй үед шинээс хуучин руу; _id нь тогтвортой дараалал өгнө
        .skip((page - 1) * per_page)
        .limit(per_page)
    )

    result = []

    for video in videos:
        
        anime = anime_collection.find_one({
            "_id": ObjectId(video.get("anime_id"))
        })
        if anime is None:
            anime = {}
        result.append({
            "id": str(
                video.get("_id")
            ),
            "anime_id": str(
                video.get(
                    "anime_id",
                    ""
                )
            ),
            "title": video.get(
                "title",
                ""
            ),
            'price_type' : video.get("price_type" , 'free'),
            "anime_name" : anime.get("name", ''),
            "episode_number": video.get(
                "episode_number",
                ""
            ),
            "file_name": video.get(
                "file_name",
                ""
            ),
            "file_size": video.get(
                "file_size",
                0
            ),
            "telegram_channel_id": video.get(
                "telegram_channel_id",
                ""
            ),
            "telegram_message_id": video.get(
                "telegram_message_id",
                ""
            ),
            "is_uploaded": video.get(
                "is_uploaded",
                False
            ),
        })

    return jsonify({
        "success": True,
        "videos": result,
        "total": total,
        "page": page,
        "pages": pages,
        "per_page": per_page,
        "anime": anime_info,
    })


# =========================================================
# UPDATE VIDEO
# =========================================================

@app.route(
    "/api/admin/videos/<video_id>",
    methods=["PUT"],
)
@admin_required
def admin_update_video(video_id):

    data = request.get_json(
        silent=True
    ) or {}

    title = str(
        data.get(
            "title",
            ""
        )
    ).strip()

    episode_number = data.get(
        "episode_number"
    )
    priceType = data.get(
            "priceType", 'free'
        )
    print("🐍 File: render_server/app.py | Line: 3533 | admin_update_video ~ priceType",priceType)
    if not title:

        return jsonify({
            "success": False,
            "message": "Видео нэр хоосон байна.",
        }), 400

    try:
        episode_number = int(
            episode_number
        )

    except (
        ValueError,
        TypeError,
    ):

        return jsonify({
            "success": False,
            "message": (
                "Episode number "
                "тоо байх ёстой."
            ),
        }), 400

    result = videos_collection.update_one(
        get_video_query(
            video_id
        ),
        {
            "$set": {
                "title": title,
                "episode_number": episode_number,
                "price_type" : priceType,
                "updated_at": utcnow(),
            }
        },
    )

    if result.matched_count == 0:

        return jsonify({
            "success": False,
            "message": (
                "Видео олдсонгүй."
            ),
        }), 404

    return jsonify({
        "success": True,
        "message": (
            "Видео амжилттай "
            "засагдлаа."
        ),
    })


# =========================================================
# DELETE VIDEO
# =========================================================

@app.route(
    "/api/admin/videos/<video_id>",
    methods=["DELETE"],
)
@admin_required
def admin_delete_video(video_id):

    query = get_video_query(video_id)
    video = videos_collection.find_one(query, {"r2_cache": 1, "disk_segment": 1})

    if not video:
        return jsonify({
            "success": False,
            "message": "Видео олдсонгүй.",
        }), 404

    result = videos_collection.delete_one({"_id": video["_id"]})

    if result.deleted_count == 0:

        return jsonify({
            "success": False,
            "message": "Видео олдсонгүй.",
        }), 404

    # Mongo-оос устсаны дараа R2 cache-ийг цэвэрлэнэ (алдаа гарвал зөвхөн log)
    r2_delete_caches([video.get("r2_cache")])
    disk_segment_delete([video.get("disk_segment")])

    return jsonify({
        "success": True,
        "message": (
            "Видео амжилттай "
            "устгагдлаа."
        ),
    })


# =========================================================
# DELETE ALL VIDEOS
# =========================================================

@app.route(
    "/api/admin/videos",
    methods=["DELETE"],
)
@admin_required
def admin_delete_all_videos():

    r2_caches, disk_segments = [], []
    for v in videos_collection.find(
        {"$or": [{"r2_cache": {"$ne": None}}, {"disk_segment": {"$ne": None}}]},
        {"r2_cache": 1, "disk_segment": 1},
    ):
        r2_caches.append(v.get("r2_cache"))
        disk_segments.append(v.get("disk_segment"))

    result = videos_collection.delete_many(
        {}
    )

    r2_delete_caches(r2_caches)
    disk_segment_delete(disk_segments)

    return jsonify({
        "success": True,
        "deleted_count": (
            result.deleted_count
        ),
        "message": (
            f"{result.deleted_count} "
            "видео устгагдлаа."
        ),
    })

@app.route(
    "/api/admin/files/upload",
    methods=["POST"],
)
@admin_required
def admin_upload_file():

    uploaded_file = (
        request.files.get(
            "file"
        )
    )

    name = str(
        request.form.get(
            "name",
            ""
        )
    ).strip()

    description = str(
        request.form.get(
            "description",
            ""
        )
    ).strip()


    # ==========================================
    # VALIDATE
    # ==========================================

    if not uploaded_file:

        return jsonify({
            "success": False,
            "message": (
                "Файл сонгоогүй байна."
            ),
        }), 400


    if not uploaded_file.filename:

        return jsonify({
            "success": False,
            "message": (
                "Файлын нэр байхгүй байна."
            ),
        }), 400


    if not allowed_upload_file(
        uploaded_file.filename
    ):

        return jsonify({
            "success": False,
            "message": (
                "PDF, ZIP, RAR файл "
                "upload хийх боломжтой."
            ),
        }), 400


    original_file_name = (
        uploaded_file.filename
    )

    suffix = (
        Path(
            original_file_name
        )
        .suffix
        .lower()
    )


    if not name:

        name = (
            Path(
                original_file_name
            ).stem
        )


    temp_path = None


    try:

        # ======================================
        # TEMP SAVE
        # ======================================

        with tempfile.NamedTemporaryFile(
            delete=False,
            suffix=suffix,
        ) as temp_file:

            temp_path = (
                temp_file.name
            )


        uploaded_file.save(
            temp_path
        )


        # ======================================
        # FILE META
        # ======================================

        file_size = (
            os.path.getsize(
                temp_path
            )
        )

        mime_type = (
            mimetypes.guess_type(
                original_file_name
            )[0]
            or
            "application/octet-stream"
        )


        # ======================================
        # TELEGRAM
        # ======================================

        telegram_result = upload_file_to_telegram_sync(
            temp_path,
            caption=name,
        )


        if not telegram_result.get(
            "success"
        ):

            raise RuntimeError(
                "Telegram upload failed"
            )


        # ======================================
        # MONGODB
        # ======================================

        document = {

            "name": name,

            "description":
                description,

            "file_name":
                telegram_result.get(
                    "file_name"
                )
                or
                original_file_name,

            "file_type":
                suffix.lstrip(
                    "."
                ),

            "mime_type":
                mime_type,

            "file_size":
                telegram_result.get(
                    "file_size",
                    file_size,
                ),

            "telegram_channel_id":
                telegram_result[
                    "channel_id"
                ],

            "telegram_message_id":
                telegram_result[
                    "message_id"
                ],

            "is_uploaded":
                True,

            "created_at":
                utcnow(),

            "updated_at":
                utcnow(),
        }


        result = (
            files_collection
            .insert_one(
                document
            )
        )


        return jsonify({
            "success": True,

            "message": (
                "Файл амжилттай "
                "upload хийгдлээ."
            ),

            "file": {
                "id": str(
                    result.inserted_id
                ),

                "name":
                    document["name"],

                "file_name":
                    document[
                        "file_name"
                    ],

                "file_type":
                    document[
                        "file_type"
                    ],

                "file_size":
                    document[
                        "file_size"
                    ],

                "channel_id":
                    document[
                        "telegram_channel_id"
                    ],

                "message_id":
                    document[
                        "telegram_message_id"
                    ],
            },
        })


    except Exception as e:

        print(
            "FILE UPLOAD ERROR:",
            repr(e)
        )

        return jsonify({
            "success": False,
            "message": str(e),
        }), 500


    finally:

        if (
            temp_path
            and
            os.path.exists(
                temp_path
            )
        ):

            os.remove(
                temp_path
            )
@app.route("/admin/files")
def admin_files_page():

    return render_template(
        "admin_files.html"
    )

def upload_admin_file():

    uploaded_file = request.files.get(
        "file"
    )

    name = str(
        request.form.get(
            "name",
            ""
        )
    ).strip()

    description = str(
        request.form.get(
            "description",
            ""
        )
    ).strip()


    # =====================================================
    # VALIDATE
    # =====================================================

    if not uploaded_file:

        return jsonify({
            "success": False,
            "message": "Файл сонгоогүй байна.",
        }), 400


    if not uploaded_file.filename:

        return jsonify({
            "success": False,
            "message": "Файлын нэр байхгүй байна.",
        }), 400


    if not allowed_file(
        uploaded_file.filename
    ):

        return jsonify({
            "success": False,
            "message": (
                "Зөвхөн PDF, RAR, ZIP "
                "файл upload хийх боломжтой."
            ),
        }), 400


    original_filename = (
        uploaded_file.filename
    )

    ext = os.path.splitext(
        original_filename
    )[1].lower()


    if not name:

        name = os.path.splitext(
            original_filename
        )[0]


    # =====================================================
    # TEMP FILE
    # =====================================================

    temp_path = None

    try:

        with tempfile.NamedTemporaryFile(
            delete=False,
            suffix=ext,
        ) as temp_file:

            temp_path = temp_file.name

            uploaded_file.save(
                temp_path
            )


        file_size = os.path.getsize(
            temp_path
        )

        mime_type = (
            mimetypes.guess_type(
                original_filename
            )[0]
            or
            "application/octet-stream"
        )


        # =================================================
        # TELEGRAM UPLOAD
        # =================================================

        telegram_result = upload_file_to_telegram_sync(
            temp_path,
            caption=original_filename,
        )


        telegram_channel_id = (
            telegram_result[
                "channel_id"
            ]
        )

        telegram_message_id = (
            telegram_result[
                "message_id"
            ]
        )


        # =================================================
        # SAVE MONGODB
        # =================================================

        document = {

            "name": name,

            "file_name":
                original_filename,

            "file_type":
                ext.replace(
                    ".",
                    ""
                ),

            "mime_type":
                mime_type,

            "file_size":
                file_size,

            "telegram_channel_id":
                telegram_channel_id,

            "telegram_message_id":
                telegram_message_id,

            "description":
                description,

            "is_uploaded":
                True,

            "created_at":
                utcnow(),

            "updated_at":
                utcnow(),
        }


        result = (
            files_collection
            .insert_one(
                document
            )
        )


        return jsonify({
            "success": True,

            "message":
                "Файл амжилттай upload хийгдлээ.",

            "file": {
                "id": str(
                    result.inserted_id
                ),
                "name": name,
                "file_name":
                    original_filename,
                "file_type":
                    document[
                        "file_type"
                    ],
                "file_size":
                    file_size,
                "telegram_channel_id":
                    telegram_channel_id,
                "telegram_message_id":
                    telegram_message_id,
            },
        })


    except Exception as e:

        print(
            "FILE UPLOAD ERROR:",
            str(e)
        )

        return jsonify({
            "success": False,
            "message": str(e),
        }), 500


    finally:

        if (
            temp_path
            and
            os.path.exists(
                temp_path
            )
        ):

            os.remove(
                temp_path
            )

@app.route(
    "/api/admin/files",
    methods=["GET"],
)
def admin_get_files():

    files = list(
        files_collection.find(
            {}
        ).sort(
            "created_at",
            -1,
        )
    )

    result = []

    for file in files:

        channel_id = file.get(
            "telegram_channel_id"
        )

        message_id = file.get(
            "telegram_message_id"
        )

        telegram_link = None

        # Private channel/supergroup link:
        # -1001234567890 -> 1234567890
        if (
            channel_id
            and
            message_id
        ):

            channel_str = str(
                channel_id
            )

            if channel_str.startswith(
                "-100"
            ):

                internal_id = (
                    channel_str[4:]
                )

                telegram_link = (
                    f"https://t.me/c/"
                    f"{internal_id}/"
                    f"{message_id}"
                )


        created_at = file.get(
            "created_at"
        )


        result.append({

            "id": str(
                file.get("_id")
            ),

            "name": file.get(
                "name",
                ""
            ),

            "description": file.get(
                "description",
                ""
            ),

            "file_name": file.get(
                "file_name",
                ""
            ),

            "file_type": file.get(
                "file_type",
                ""
            ),

            "mime_type": file.get(
                "mime_type",
                ""
            ),

            "file_size": file.get(
                "file_size",
                0
            ),

            "telegram_channel_id":
                channel_id,

            "telegram_message_id":
                message_id,

            "telegram_link":
                telegram_link,

            "is_uploaded": file.get(
                "is_uploaded",
                False
            ),

            "created_at": (
                created_at.isoformat()
                if created_at
                else None
            ),
        })


    return jsonify({
        "success": True,
        "files": result,
    })

@app.get("/admin/users")
@login_required
def admin_users_page():
    if not is_admin(current_user()):
        abort(403)

    users = list(
        users_collection.find(
            {},
            {"password_hash": 0}
        ).sort("created_at", -1)
    )

    # Монголын цагаар (UTC+8) өнөөдрийн 00:00-г naive UTC болгож харьцуулна
    mn_now = utcnow() + timedelta(hours=8)
    today_start_utc = mn_now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=8)

    today_count = 0
    email_verified_count = 0
    email_pin_count = 0
    for user in users:
        user["_id"] = str(user["_id"])
        # Hash-ийг template руу дамжуулахгүй, зөвхөн байгаа эсэхийг
        user["has_pin"] = bool(user.pop("login_pin_hash", None))
        user["email_verified"] = bool(user.get("email") and user.get("email_verified_at"))
        user["has_email_pin"] = bool(user.pop("email_pin_hash", None))
        if user["email_verified"]:
            email_verified_count += 1
            if user["has_email_pin"]:
                email_pin_count += 1
        last = user.get("last_login_at")
        if isinstance(last, datetime) and last.tzinfo is not None:
            last = last.astimezone(timezone.utc).replace(tzinfo=None)
        user["logged_in_today"] = isinstance(last, datetime) and last >= today_start_utc
        if user["logged_in_today"]:
            today_count += 1

    return render_template(
        "admin_users.html",
        users=users,
        today_count=today_count,
        verify_enabled=phone_verify_enabled(),
        google_enabled=_auth_settings().get("google_login_enabled", True),
        google_configured=google_login_configured(),
        email_verified_count=email_verified_count,
        email_pin_count=email_pin_count,
        current_user_id=str(session.get("user_id") or ""),
    )


@app.delete("/api/admin/users/<user_id>")
@login_required
def admin_user_delete(user_id):
    if not is_admin(current_user()):
        return jsonify({
            "ok": False,
            "message": "Admin эрх шаардлагатай."
        }), 403

    if not ObjectId.is_valid(user_id):
        return jsonify({
            "ok": False,
            "message": "User ID буруу байна."
        }), 400

    current_user_id = str(session.get("user_id") or "")

    if current_user_id == user_id:
        return jsonify({
            "ok": False,
            "message": "Өөрийн admin хэрэглэгчийг устгах боломжгүй."
        }), 400

    user = users_collection.find_one({
        "_id": ObjectId(user_id)
    })

    if not user:
        return jsonify({
            "ok": False,
            "message": "Хэрэглэгч олдсонгүй."
        }), 404

    result = users_collection.delete_one({
        "_id": ObjectId(user_id)
    })

    if result.deleted_count != 1:
        return jsonify({
            "ok": False,
            "message": "Хэрэглэгч устгаж чадсангүй."
        }), 500

    return jsonify({
        "ok": True,
        "message": "Хэрэглэгч амжилттай устлаа."
    })
def upload_download_cover_to_cloudinary(file):
    if not file or not file.filename:
        return None

    if file.mimetype not in ("image/jpeg", "image/png", "image/webp"):
        raise ValueError("Cover зураг JPG, PNG, WEBP байх ёстой.")

    image_bytes = file.read(MAX_COVER_SIZE + 1)

    if not image_bytes or len(image_bytes) > MAX_COVER_SIZE:
        raise ValueError("Cover зураг 5 MB-аас бага байх ёстой.")

    import io

    try:
        with Image.open(io.BytesIO(image_bytes)) as image:
            if image.format not in ("JPEG", "PNG", "WEBP"):
                raise ValueError("Зургийн формат буруу байна.")
            image.verify()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise ValueError("Зургийн файл гэмтсэн эсвэл буруу байна.")

    result = cloudinary.uploader.upload(
        image_bytes,
        folder="download/covers",
        resource_type="image",
        transformation=[
            {"quality": "auto", "fetch_format": "auto"}
        ]
    )

    return {
        "url": result["secure_url"],
        "public_id": result["public_id"]
    }


def delete_download_cover_from_cloudinary(cover):
    public_id = (cover or {}).get("public_id")

    if public_id:
        cloudinary.uploader.destroy(
            public_id,
            resource_type="image",
            invalidate=True
        )
@app.route("/admin/download-items")
def admin_download_items():
    if not session.get("user_id"):
        return redirect(url_for("login"))

    # Энд одоо байгаа project-ийн admin эрх шалгах логикийг ашиглана.
    if not is_admin(current_user()):
        abort(403)

    return render_template("download_items.html")

from urllib.parse import urlsplit

def validate_external_url(value):
    value = (value or "").strip()

    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or len(value) > 2048
        ):
            raise ValueError()
    except ValueError:
        raise ValueError("External URL хүчинтэй HTTPS холбоос байх ёстой.")

    return value

@app.route("/admin/api/upload", methods=["POST"])
@admin_required
def admin_upload():
    # ==========================================
    # 1. FORM VALUES
    # ==========================================
    title = request.form.get("title", "").strip()
    description = request.form.get("description", "").strip()
    category = request.form.get("category", "other").strip().lower()
    print("🐍 File: render_server/app.py | Line: 4527 | admin_upload ~ category",category)
    access_type = request.form.get("access_type", "free").strip().lower()
    storage_type = request.form.get("storage_type", "telegram").strip().lower()
    price_raw = request.form.get("price", "0").strip()

    file = request.files.get("file")
    cover_file = request.files.get("cover")

    # ==========================================
    # 2. VALIDATION
    # ==========================================
    if not title or len(title) > 200:
        return jsonify({
            "success": False,
            "message": "Item нэр 1–200 тэмдэгт байх ёстой."
        }), 400

    if category not in DOWNLOAD_CATEGORIES:
        return jsonify({
            "success": False,
            "message": "Category буруу байна."
        }), 400

    if access_type not in ("free", "paid"):
        return jsonify({
            "success": False,
            "message": "Access type буруу байна."
        }), 400

    if storage_type not in ("telegram", "external"):
        return jsonify({
            "success": False,
            "message": "Storage type буруу байна."
        }), 400

    try:
        if access_type == "paid":
            if not price_raw.isdigit():
                raise ValueError()

            price = int(price_raw)

            if price <= 0:
                raise ValueError()
        else:
            price = 0

    except (ValueError, TypeError):
        return jsonify({
            "success": False,
            "message": "Үнэ зөв оруулна уу."
        }), 400

    # ==========================================
    # 3. EXTERNAL URL VALIDATION
    # ==========================================
    external_url = None

    if storage_type == "external":
        try:
            external_url = validate_external_url(
                request.form.get("external_url")
            )
        except ValueError as exc:
            return jsonify({
                "success": False,
                "message": str(exc)
            }), 400

    # ==========================================
    # 4. TELEGRAM FILE VALIDATION
    # ==========================================
    filename = ""
    file_type = ""
    file_size = 0

    if storage_type == "telegram":
        if not file or not file.filename:
            return jsonify({
                "success": False,
                "message": "Telegram файл сонгоно уу."
            }), 400

        filename = secure_filename(file.filename)

        if not filename:
            return jsonify({
                "success": False,
                "message": "Файлын нэр буруу байна."
            }), 400

        file_type = Path(filename).suffix.lower().lstrip(".")

    # ==========================================
    # 5. UPLOAD + SAVE
    # ==========================================
    telegram_data = None
    cover_data = None
    mongo_saved = False

    try:
        # --------------------------------------
        # A. TELEGRAM UPLOAD
        # --------------------------------------
        if storage_type == "telegram":
            with tempfile.TemporaryDirectory() as temp_dir:
                file_path = os.path.join(temp_dir, filename)
                file.save(file_path)

                file_size = os.path.getsize(file_path)

                if file_size == 0:
                    return jsonify({
                        "success": False,
                        "message": "Хоосон файл upload хийх боломжгүй."
                    }), 400

                is_video = file_type in {
                    "mp4", "mkv", "mov", "webm", "avi"
                }

                upload_result = upload_video_to_telegram_sync(
                    file_path,
                    caption=title,
                    is_video=is_video,
                )

                if not upload_result or not upload_result.get("success"):
                    raise RuntimeError("Telegram upload амжилтгүй.")

                telegram_data = {
                    "channel_id": upload_result.get("channel_id"),
                    "message_id": upload_result.get("message_id"),
                    "file_name": filename,
                    "file_size": upload_result.get("file_size", file_size)
                }

        # --------------------------------------
        # B. CLOUDINARY COVER UPLOAD
        # --------------------------------------
        if cover_file and cover_file.filename:
            cover_data = upload_download_cover_to_cloudinary(
                cover_file
            )

        # --------------------------------------
        # C. MONGODB SAVE
        # --------------------------------------
        now = datetime.now(timezone.utc)

        item = {
            "item_type": "download",
            "title": title,
            "description": description,
            "category": category,
            "access_type": access_type,
            "price": price,
            "currency": "MNT",
            "storage_type": storage_type,
            "external_url": external_url,
            "file_type": file_type,
            "telegram": telegram_data,
            "cover": cover_data,
            "is_published": True,
            "download_count": 0,
            "created_at": now,
            "updated_at": now
        }
        print("🐍 File: render_server/app.py | Line: 4697 | admin_upload ~ item",item)

        result = zip_files.insert_one(item)
        mongo_saved = True

        # --------------------------------------
        # D. RESPONSE
        # --------------------------------------
        return jsonify({
            "success": True,
            "message": (
                "External Link амжилттай бүртгэгдлээ."
                if storage_type == "external"
                else "Telegram файл амжилттай бүртгэгдлээ."
            ),
            "item_id": str(result.inserted_id),
            "storage_type": storage_type,
            "telegram": telegram_data,
            "external_url": external_url,
            "cover": cover_data
        }), 201

    except ValueError as exc:
        return jsonify({
            "success": False,
            "message": str(exc)
        }), 400

    except Exception:
        current_app.logger.exception("Admin upload failed")

        if cover_data and not mongo_saved:
            try:
                delete_download_cover_from_cloudinary(cover_data)
            except Exception:
                current_app.logger.exception(
                    "Cloudinary cover rollback failed"
                )

        return jsonify({
            "success": False,
            "message": "Item бүртгэхэд алдаа гарлаа."
        }), 500

@app.route("/admin/api/download-items", methods=["GET"])
@admin_required
def get_download_items():
    try:
        items = list(
            zip_files.find({
                "item_type": "download"
            }).sort("created_at", -1)
        )

        for item in items:
            item["_id"] = str(item["_id"])

            item["cover_url"] = (
                (item.get("cover") or {}).get("url")
            )

            item["category"] = item.get("category", "other")

            if isinstance(item.get("created_at"), datetime):
                item["created_at"] = item["created_at"].isoformat()

            if isinstance(item.get("updated_at"), datetime):
                item["updated_at"] = item["updated_at"].isoformat()

        return jsonify({
            "success": True,
            "items": items,
            "total": len(items)
        }), 200

    except Exception:
        current_app.logger.exception("Get download items failed")

        return jsonify({
            "success": False,
            "message": "Бүртгэлүүдийг авахад алдаа гарлаа."
        }), 500

@app.route("/admin/api/download-items/<item_id>", methods=["PATCH"])
@admin_required
def update_download_item(item_id):
    try:
        object_id = ObjectId(item_id)
    except (InvalidId, TypeError):
        return jsonify({
            "success": False,
            "message": "Item ID буруу."
        }), 400

    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({
            "success": False,
            "message": "JSON өгөгдөл буруу."
        }), 400

    title = data.get("title", "")
    description = data.get("description", "")
    category = data.get("category", "other")
    access_type = data.get("access_type", "free")
    is_published = data.get("is_published", False)

    if not isinstance(title, str) or not title.strip() or len(title) > 200:
        return jsonify({
            "success": False,
            "message": "Item нэр буруу."
        }), 400

    if not isinstance(description, str):
        return jsonify({
            "success": False,
            "message": "Тайлбар буруу."
        }), 400

    if category not in DOWNLOAD_CATEGORIES:
        return jsonify({
            "success": False,
            "message": "Category буруу."
        }), 400

    if access_type not in ("free", "paid"):
        return jsonify({
            "success": False,
            "message": "Access type буруу."
        }), 400

    if not isinstance(is_published, bool):
        return jsonify({
            "success": False,
            "message": "Published утга буруу."
        }), 400

    try:
        raw_price = data.get("price", 0)

        if access_type == "paid":
            if isinstance(raw_price, bool):
                raise ValueError()

            if not str(raw_price).isdigit():
                raise ValueError()

            price = int(raw_price)

            if price <= 0:
                raise ValueError()
        else:
            price = 0

    except (TypeError, ValueError):
        return jsonify({
            "success": False,
            "message": "Үнэ буруу."
        }), 400

    update_data = {
        "title": title.strip(),
        "description": description.strip(),
        "category": category,
        "access_type": access_type,
        "price": price,
        "currency": "MNT",
        "is_published": is_published,
        "updated_at": datetime.now(timezone.utc)
    }
    print("🐍 File: render_server/app.py | Line: 4867 | update_download_item ~ update_data",update_data)

    try:
        result = zip_files.update_one(
            {
                "_id": object_id,
                "item_type": "download"
            },
            {"$set": update_data}
        )

        if not result.matched_count:
            return jsonify({
                "success": False,
                "message": "Item олдсонгүй."
            }), 404

        return jsonify({
            "success": True,
            "message": "Item амжилттай шинэчлэгдлээ.",
            "item_id": item_id
        }), 200

    except Exception:
        current_app.logger.exception("Update download item failed")

        return jsonify({
            "success": False,
            "message": "Item засахад алдаа гарлаа."
        }), 500

@app.route("/admin/api/download-items/<item_id>/cover", methods=["POST"])
@admin_required
def update_download_item_cover(item_id):
    try:
        object_id = ObjectId(item_id)
    except (InvalidId, TypeError):
        return jsonify({
            "success": False,
            "message": "Item ID буруу."
        }), 400

    item = zip_files.find_one({
        "_id": object_id,
        "item_type": "download"
    })

    if not item:
        return jsonify({
            "success": False,
            "message": "Item олдсонгүй."
        }), 404

    cover_file = request.files.get("cover")

    if not cover_file or not cover_file.filename:
        return jsonify({
            "success": False,
            "message": "Cover зураг сонгоно уу."
        }), 400

    new_cover = None

    try:
        new_cover = upload_download_cover_to_cloudinary(
            cover_file
        )

        result = zip_files.update_one(
            {
                "_id": object_id,
                "item_type": "download"
            },
            {
                "$set": {
                    "cover": new_cover,
                    "updated_at": datetime.now(timezone.utc)
                }
            }
        )

        if result.matched_count == 0:
            delete_download_cover_from_cloudinary(new_cover)
            return jsonify({
                "success": False,
                "message": "Item олдсонгүй."
            }), 404

        old_cover = item.get("cover")

        if old_cover:
            try:
                delete_download_cover_from_cloudinary(old_cover)
            except Exception:
                current_app.logger.exception(
                    "Old Cloudinary cover cleanup failed"
                )

        return jsonify({
            "success": True,
            "message": "Cover зураг шинэчлэгдлээ.",
            "cover": new_cover
        }), 200

    except ValueError as exc:
        return jsonify({
            "success": False,
            "message": str(exc)
        }), 400

    except Exception:
        current_app.logger.exception("Update cover failed")

        if new_cover:
            try:
                delete_download_cover_from_cloudinary(new_cover)
            except Exception:
                current_app.logger.exception("Cover rollback failed")

        return jsonify({
            "success": False,
            "message": "Cover зураг солиход алдаа гарлаа."
        }), 500


@app.route("/admin/api/download-items/<item_id>", methods=["DELETE"])
@admin_required
def delete_download_item(item_id):
    try:
        object_id = ObjectId(item_id)
    except (InvalidId, TypeError):
        return jsonify({
            "success": False,
            "message": "Item ID буруу."
        }), 400

    try:
        item = zip_files.find_one({
            "_id": object_id,
            "item_type": "download"
        })

        if not item:
            return jsonify({
                "success": False,
                "message": "Item олдсонгүй."
            }), 404

        result = zip_files.delete_one({
            "_id": object_id,
            "item_type": "download"
        })

        if not result.deleted_count:
            return jsonify({
                "success": False,
                "message": "Item устгагдсангүй."
            }), 404

        cover = item.get("cover")

        if cover:
            try:
                delete_download_cover_from_cloudinary(cover)
            except Exception:
                current_app.logger.exception(
                    "Cloudinary delete failed"
                )

        return jsonify({
            "success": True,
            "message": "Item устгагдлаа. Telegram файл хэвээр үлдсэн.",
            "item_id": item_id
        }), 200

    except Exception:
        current_app.logger.exception("Delete download item failed")

        return jsonify({
            "success": False,
            "message": "Item устгахад алдаа гарлаа."
        }), 500

import re

@app.route("/software")
def software_page():
    user = current_user()          # <-- NEMNE
    q = request.args.get("q", "").strip()[:100]
    category = request.args.get("category", "").strip().lower()

    query = {
        "item_type": "download",
        "is_published": True,
    }

    if category:
        query["category"] = category

    if q:
        query["title"] = {"$regex": re.escape(q), "$options": "i"}   # <-- re.escape


    items = list(
        zip_files.find(query).sort("created_at", -1)
    )

    for item in items:
        item["_id"] = str(item["_id"])
        item["cover_url"] = (item.get("cover") or {}).get("url")
        item["detail_url"] = url_for(
            "software_detail_page",
            item_id=item["_id"]
        )

    return render_template(
        "software/list.html",
        items=items,
        selected_category=category,
        search_query=q,
        user=user,                                        # <-- NEMNE
        is_admin_user=(is_admin(user) if user else False),  # <-- NEMNE
    )


def format_file_size(size):
    if not size:
        return None
    size = float(size)
    if size < 1024 ** 2:
        return f"{size / 1024:.1f} KB"
    if size < 1024 ** 3:
        return f"{size / 1024 ** 2:.1f} MB"
    return f"{size / 1024 ** 3:.2f} GB"


def user_can_download(user, item):
    """Free bol hen ch tatna. Paid bol tulbur shalgana."""
    if item.get("access_type") != "paid":
        return True

    if not user:
        return False

    if is_admin(user):
        return True

    # TODO: tanii tulburiin collection-oor shalgana, jishee:
    # return purchases_collection.find_one({
    #     "user_id": str(user["_id"]),
    #     "item_id": str(item["_id"]),
    #     "status": "paid",
    # }) is not None
    return False

@app.route("/software/<item_id>")
def software_detail_page(item_id):

    user = get_current_user()
    if not user:
        return render_template("login.html")
    try:
        object_id = ObjectId(item_id)
    except Exception:
        abort(404)

    item = zip_files.find_one({
        "_id": object_id,
        "item_type": "download",
        "is_published": True,
    })

    if not item:
        abort(404)

    item["_id"] = str(item["_id"])
    item["cover_url"] = (item.get("cover") or {}).get("url")
    item["file_size_text"] = format_file_size(
        (item.get("telegram") or {}).get("file_size")
    )

    # Tostoi item-uud (neg category, ugui item-ees busad)
    related_items = list(
        zip_files.find({
            "item_type": "download",
            "is_published": True,
            "category": item.get("category"),
            "_id": {"$ne": object_id},
        }).sort("created_at", -1).limit(6)
    )

    for rel in related_items:
        rel["_id"] = str(rel["_id"])
        rel["cover_url"] = (rel.get("cover") or {}).get("url")
        rel["detail_url"] = url_for("software_detail_page", item_id=rel["_id"])

    return render_template(
        "software/detail.html",
        item=item,
        related_items=related_items,
        has_access=user_can_download(user, item),
        user=user,
        is_admin_user=(is_admin(user) if user else False),
    )


@app.route("/software/<item_id>/download")
def software_download(item_id):
    user = current_user()

    try:
        object_id = ObjectId(item_id)
    except Exception:
        abort(404)

    item = zip_files.find_one({
        "_id": object_id,
        "item_type": "download",
        "is_published": True,
    })

    if not item:
        abort(404)

    if not user_can_download(user, item):
        if not user:
            return redirect("/login")
        abort(403)

    zip_files.update_one(
        {"_id": object_id},
        {"$inc": {"download_count": 1}}
    )

    # External link bol shuud shiljuulne
    if item.get("storage_type") == "external":
        return redirect(item["external_url"])

    # Telegram file
    telegram = item.get("telegram") or {}
    # TODO: tanii Telegram-aas file tatah function-oo end duudna
    # (channel_id = telegram["channel_id"], message_id = telegram["message_id"])
    abort(501)
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5004)), debug=False)
