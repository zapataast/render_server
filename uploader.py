import os
from pathlib import Path

from telethon import TelegramClient
from telethon.sessions import StringSession
import asyncio
import tempfile
import threading
import time

TELEGRAM_CACHE_TTL = 10 * 60
# Channel entity өөрчлөгддөггүй, харин resolve_channel (iter_dialogs) удаан тул удаан хадгална.
TELEGRAM_CHANNEL_CACHE_TTL = 6 * 60 * 60
# Media-ийн file_reference хэдэн цагийн дараа хуучирч болно. Хуучирвал
# telegram_range_stream алдаан дээр cache-ийг устгаж, дараагийн request дахин авна.
TELEGRAM_MEDIA_CACHE_TTL = 60 * 60
TELEGRAM_CHUNK_SIZE = 512 * 1024

_telegram_channel_cache = {}
_telegram_message_cache = {}
_telegram_cache_lock = threading.Lock()
def _required_env(name):
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"{name} environment variable is required.")
    return value


def _build_client():
    api_id = int(_required_env("TELEGRAM_API_ID"))
    api_hash = _required_env("TELEGRAM_API_HASH")
    session_string = os.getenv("TELEGRAM_SESSION", "").strip()

    if session_string:
        session = StringSession(session_string)
    else:
        # Local development fallback only. On Render, TELEGRAM_SESSION is recommended.
        session = os.getenv("TELEGRAM_SESSION_FILE", "telegram_session")

    return TelegramClient(session, api_id, api_hash)

async def _upload(file_path, caption, supports_streaming, force_document):
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"File not found: {file_path}")

    channel_id = int(_required_env("TELEGRAM_CHANNEL_ID"))

    message = await _client.send_file(
        channel_id,
        str(path),
        caption=caption,
        supports_streaming=supports_streaming,
        force_document=force_document,
    )

    return {
        "success": True,
        "channel_id": channel_id,
        "message_id": message.id,
        "file_name": message.file.name if message.file else path.name,
        "file_size": message.file.size if message.file else path.stat().st_size,
    }

def upload_video_to_telegram_sync(file_path, caption="", is_video=True):
    return run_tg(
        _upload(file_path, caption, is_video, not is_video),
        timeout=3600,
    )


def upload_file_to_telegram_sync(file_path, caption=""):
    """PDF/RAR/ZIP зэрэг файлыг document хэлбэрээр илгээнэ."""
    return upload_video_to_telegram_sync(file_path, caption=caption, is_video=False)


_loop = None
_client = None
_init_error = None
_ready = threading.Event()
_start_lock = threading.Lock()
_started = False


def _loop_worker():
    global _loop, _client, _init_error

    _loop = asyncio.new_event_loop()
    asyncio.set_event_loop(_loop)

    try:
        _client = _build_client()  # TELEGRAM_SESSION-тэй хувилбар

        async def _init():
            await _client.connect()
            if not await _client.is_user_authorized():
                raise RuntimeError("Telegram session authorized биш байна.")

        _loop.run_until_complete(_init())
    except Exception as e:
        _init_error = e
        _ready.set()
        return

    _ready.set()
    _loop.run_forever()


def ensure_started():
    global _started

    with _start_lock:
        if not _started:
            threading.Thread(
                target=_loop_worker,
                name="telegram-loop",
                daemon=True,
            ).start()
            _started = True

    _ready.wait(timeout=30)

    if _init_error:
        raise _init_error
    if _client is None:
        raise RuntimeError("Telegram client эхлээгүй байна.")


def run_tg(coro, timeout=60):
    """Sync кодоос background loop дээр coroutine ажиллуулна."""
    ensure_started()
    return asyncio.run_coroutine_threadsafe(coro, _loop).result(timeout)


def _cache_get(cache, key):
    now = time.time()

    with _telegram_cache_lock:
        item = cache.get(key)

        if not item:
            return None

        expires_at, value = item

        if expires_at <= now:
            cache.pop(key, None)
            return None

        return value


def _cache_set(cache, key, value, ttl=TELEGRAM_CACHE_TTL):
    with _telegram_cache_lock:
        cache[key] = (
            time.time() + ttl,
            value,
        )
async def get_cached_telegram_channel(client, channel_id):
    cache_key = int(channel_id)

    channel = _cache_get(
        _telegram_channel_cache,
        cache_key,
    )

    if channel is not None:
        return channel

    channel = await resolve_channel(
        client,
        channel_id,
    )

    if channel is not None:
        _cache_set(
            _telegram_channel_cache,
            cache_key,
            channel,
            ttl=TELEGRAM_CHANNEL_CACHE_TTL,
        )

    return channel


def _cache_delete(cache, key):
    with _telegram_cache_lock:
        cache.pop(key, None)
async def resolve_channel(client, channel_id):
    target = int(channel_id)
    async for dialog in client.iter_dialogs():
        if dialog.id == target:
            return dialog.entity
    raise RuntimeError(f"Telegram channel олдсонгүй: {channel_id}")


async def get_telegram_message(
    client,
    channel,
    channel_id,
    message_id,
):
    key = (
        int(channel_id),
        int(message_id),
    )

    if key in MESSAGE_CACHE:
        return MESSAGE_CACHE[key]

    message = await client.get_messages(
        channel,
        ids=int(message_id),
    )

    if not message or not message.media:
        raise RuntimeError(
            "Telegram video олдсонгүй."
        )

    MESSAGE_CACHE[key] = message

    return message
async def get_cached_telegram_media(client, channel, channel_id, message_id):
    key = (int(channel_id), int(message_id))

    media = _cache_get(_telegram_message_cache, key)
    if media is not None:
        return media

    message = await client.get_messages(channel, ids=int(message_id))

    if not message or not message.media:
        raise RuntimeError("Telegram video олдсонгүй.")

    _cache_set(_telegram_message_cache, key, message.media, ttl=TELEGRAM_MEDIA_CACHE_TTL)
    return message.media
def telegram_range_stream(channel_id, message_id, start, end):
    ensure_started()
    client = _client

    start = int(start)
    end = int(end)
    remaining = end - start + 1

    if remaining <= 0:
        return

    iterator = None

    try:
        channel = run_tg(get_cached_telegram_channel(client, channel_id))
        media = run_tg(
            get_cached_telegram_media(client, channel, channel_id, message_id)
        )

        aligned_start = (start // TELEGRAM_CHUNK_SIZE) * TELEGRAM_CHUNK_SIZE
        skip_bytes = start - aligned_start

        async def _open():
            it = client.iter_download(
                media,
                offset=aligned_start,
                request_size=TELEGRAM_CHUNK_SIZE,
            )
            return it, it.__aiter__()

        iterator, ait = run_tg(_open())

        async def _next():
            try:
                return await ait.__anext__()
            except StopAsyncIteration:
                return None

        started_at = time.time()
        last_log_at = started_at
        sent_bytes = 0

        while remaining > 0:
            chunk = run_tg(_next(), timeout=30)

            if not chunk:
                break

            chunk = bytes(chunk)

            if skip_bytes > 0:
                if skip_bytes >= len(chunk):
                    skip_bytes -= len(chunk)
                    continue
                chunk = chunk[skip_bytes:]
                skip_bytes = 0

            if len(chunk) > remaining:
                chunk = chunk[:remaining]

            if not chunk:
                break

            remaining -= len(chunk)
            sent_bytes += len(chunk)

            now = time.time()
            if now - last_log_at >= 2:
                elapsed = now - started_at
                print(
                    f"[TELEGRAM STREAM] sent={sent_bytes/1024/1024:.2f} MB | "
                    f"speed={sent_bytes/elapsed/1024:.2f} KB/s"
                )
                last_log_at = now

            yield chunk

    except GeneratorExit:
        return

    except Exception:
        # file reference хуучирсан байж болно
        _cache_delete(
            _telegram_message_cache,
            (int(channel_id), int(message_id)),
        )
        raise

    finally:
        # client-ийг disconnect ХИЙХГҮЙ, зөвхөн iterator-ийг хаана
        if iterator is not None:
            async def _close():
                r = iterator.close()
                if asyncio.iscoroutine(r):
                    await r
            try:
                run_tg(_close(), timeout=10)
            except Exception:
                pass

# =====================================================================
# CLOUDFLARE R2 — видеоны эхний хэсгийг (≈3 минут) хурдан эхлүүлэхэд зориулж хадгална
# =====================================================================
# Зөвхөн ШИНЭЭР upload хийсэн видеод ажиллана. Хуучин видеонууд Telegram-аас
# л уншигдана. R2 env тохируулаагүй эсвэл R2 алдаа гарвал Telegram руу буцна.
#
# Mongo video doc-д хадгалагдах бүтэц:
#   "r2_cache": {
#       "head_key": "...", "head_bytes": int,          # [0, head_bytes) байт
#       "tail_key": "..." | None, "tail_start": int|None # moov атом файлын төгсгөлд байвал
#   }

R2_HEAD_SECONDS = int(os.getenv("R2_HEAD_SECONDS", "240"))
R2_HEAD_FALLBACK_BYTES = 50 * 1024 * 1024   # duration мэдэгдэхгүй үед
R2_HEAD_MAX_BYTES = 200 * 1024 * 1024       # нэг видеонд хамгийн ихдээ
R2_TAIL_MAX_BYTES = 32 * 1024 * 1024        # moov атом үүнээс том бол tail хадгалахгүй
R2_STREAM_CHUNK = 256 * 1024

_r2 = None
_r2_lock = threading.Lock()


def r2_enabled():
    return all(os.getenv(k) for k in (
        "R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET",
    ))


def _r2_client():
    global _r2
    with _r2_lock:
        if _r2 is None:
            import boto3
            from botocore.config import Config

            _r2 = boto3.client(
                "s3",
                endpoint_url=f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
                aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
                aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
                region_name="auto",
                config=Config(
                    signature_version="s3v4",
                    connect_timeout=5,
                    read_timeout=30,
                    retries={"max_attempts": 3, "mode": "standard"},
                    # R2 нь botocore-ийн шинэ default checksum-уудыг бүрэн дэмждэггүй
                    request_checksum_calculation="when_required",
                    response_checksum_validation="when_required",
                ),
            )
        return _r2


class _LimitedReader:
    """Файлын [offset, offset+limit) хэсгийг санах ойд бүтнээр нь ачаалалгүй уншина."""

    def __init__(self, f, limit):
        self._f = f
        self._remaining = limit

    def read(self, n=-1):
        if self._remaining <= 0:
            return b""
        if n is None or n < 0 or n > self._remaining:
            n = self._remaining
        data = self._f.read(n)
        self._remaining -= len(data)
        return data


def _find_mp4_box(path, box_type):
    """MP4-ийн дээд түвшний box-ийг (жишээ нь b"moov") хайж (offset, size) буцаана."""
    try:
        with open(path, "rb") as f:
            total = os.fstat(f.fileno()).st_size
            pos = 0
            while pos + 8 <= total:
                f.seek(pos)
                header = f.read(8)
                size = int.from_bytes(header[:4], "big")
                kind = header[4:8]
                header_len = 8
                if size == 1:
                    size = int.from_bytes(f.read(8), "big")
                    header_len = 16
                elif size == 0:
                    size = total - pos
                if size < header_len:
                    return None
                if kind == box_type:
                    return pos, size
                pos += size
    except OSError:
        pass
    return None


def _r2_put_range(path, key, offset, length):
    with open(path, "rb") as f:
        f.seek(offset)
        _r2_client().upload_fileobj(
            _LimitedReader(f, length),
            os.environ["R2_BUCKET"],
            key,
            ExtraArgs={"ContentType": "application/octet-stream"},
        )


def cache_video_head_to_r2(file_path, file_size, duration, channel_id, message_id):
    """
    Видеоны эхний ~R2_HEAD_SECONDS секундийг R2 руу хуулна.
    Амжилттай бол Mongo-д хадгалах dict, үгүй бол None буцаана.
    R2 алдаа нь upload-ыг унагахгүй — видео Telegram-аас тоглосоор байна.
    """
    if not r2_enabled():
        return None

    try:
        file_size = int(file_size)
        duration = float(duration or 0)

        if duration > 0:
            # VBR-ийн хэлбэлзэлд 10% нөөц нэмнэ
            head_bytes = int(file_size * R2_HEAD_SECONDS / duration * 1.1)
        else:
            head_bytes = R2_HEAD_FALLBACK_BYTES

        # moov атом эхэнд байвал заавал бүтнээр нь head-д оруулна
        moov = _find_mp4_box(file_path, b"moov")
        tail_start = None
        if moov:
            moov_start, moov_size = moov
            if moov_start < head_bytes:
                head_bytes = max(head_bytes, moov_start + moov_size)
            elif file_size - moov_start <= R2_TAIL_MAX_BYTES:
                # faststart биш файл: browser эхлээд төгсгөлийг асуудаг
                tail_start = moov_start

        head_bytes = max(1, min(head_bytes, R2_HEAD_MAX_BYTES, file_size))

        base = f"video-cache/{int(channel_id)}_{int(message_id)}"
        head_key = f"{base}_head"
        tail_key = f"{base}_tail" if tail_start is not None else None

        started = time.time()
        _r2_put_range(file_path, head_key, 0, head_bytes)
        if tail_key:
            _r2_put_range(file_path, tail_key, tail_start, file_size - tail_start)

        print(
            f"[R2 CACHE] {base} head={head_bytes / 1024 / 1024:.1f} MB "
            f"tail={'%.1f MB' % ((file_size - tail_start) / 1024 / 1024) if tail_key else '-'} "
            f"in {time.time() - started:.1f}s"
        )

        return {
            "head_key": head_key,
            "head_bytes": head_bytes,
            "tail_key": tail_key,
            "tail_start": tail_start,
        }
    except Exception as e:
        print("❌ [R2 CACHE] upload failed:", repr(e))
        return None


def r2_delete_caches(r2_caches):
    """
    Video doc-уудын r2_cache (head/tail) object-уудыг R2-оос устгана.
    r2_caches: r2_cache dict-үүдийн жагсаалт (None байж болно).
    Алдаа нь дуудагчийг унагахгүй — устгасан тоог буцаана.
    """
    if not r2_enabled():
        return 0

    keys = []
    for cache in r2_caches or []:
        if not cache:
            continue
        for k in (cache.get("head_key"), cache.get("tail_key")):
            if k:
                keys.append(k)

    if not keys:
        return 0

    deleted = 0
    bucket = os.environ["R2_BUCKET"]
    # delete_objects нэг удаад хамгийн ихдээ 1000 key авна
    for i in range(0, len(keys), 1000):
        batch = keys[i:i + 1000]
        try:
            resp = _r2_client().delete_objects(
                Bucket=bucket,
                Delete={"Objects": [{"Key": k} for k in batch], "Quiet": True},
            )
            errors = resp.get("Errors") or []
            for err in errors:
                print("❌ [R2 DELETE]", err.get("Key"), err.get("Code"), err.get("Message"))
            deleted += len(batch) - len(errors)
        except Exception as e:
            print("❌ [R2 DELETE] failed:", repr(e))

    print(f"[R2 DELETE] {deleted}/{len(keys)} object устгагдлаа")
    return deleted


def r2_plan_range(r2_cache, start, end):
    """
    [start, end] range-ийг R2-оос уншиж болох эсэхийг шийднэ.
    Болох бол (key, obj_start, obj_end, new_end) буцаана. new_end нь head-ийн
    хил давж байвал таслагдсан end — browser үлдсэнийг дараагийн request-ээр авна.
    """
    if not r2_cache or not r2_enabled():
        return None

    head_key = r2_cache.get("head_key")
    head_bytes = int(r2_cache.get("head_bytes") or 0)
    if head_key and start < head_bytes:
        new_end = min(end, head_bytes - 1)
        return head_key, start, new_end, new_end

    tail_key = r2_cache.get("tail_key")
    tail_start = r2_cache.get("tail_start")
    if tail_key and tail_start is not None and start >= int(tail_start):
        tail_start = int(tail_start)
        return tail_key, start - tail_start, end - tail_start, end

    return None


def r2_open_range(key, obj_start, obj_end):
    """
    R2 object-ийн range-ийг нээнэ. Response эхлэхээс ӨМНӨ дуудна —
    алдаа гарвал None буцааж, дуудагч Telegram руу буцах боломжтой.
    """
    try:
        resp = _r2_client().get_object(
            Bucket=os.environ["R2_BUCKET"],
            Key=key,
            Range=f"bytes={obj_start}-{obj_end}",
        )
    except Exception as e:
        print("❌ [R2 STREAM] open failed:", key, repr(e))
        return None

    body = resp["Body"]

    def _gen():
        try:
            for chunk in body.iter_chunks(R2_STREAM_CHUNK):
                yield chunk
        finally:
            body.close()

    return _gen()


# =====================================================================
# DISK SEGMENT — видеоны дундах хэсгийг (жишээ нь 4–10 мин) local диск дээр
# =====================================================================
# Upload хийх үед temp файлаас [start_sec, end_sec]-д харгалзах byte-уудыг
# SEGMENT_DIR руу хуулж, Mongo-д:
#   "disk_segment": {"file": "<ch>_<msg>_<start>.bin", "start": int, "end": int}
# (end — exclusive) гэж хадгална. /stream энэ хооронд орох range-ийг дискээс өгнө.
#
# АНХААР: Render-ийн энгийн диск deploy/restart-д УСТДАГ. Байнга хадгалах бол
# Render Persistent Disk холбоод SEGMENT_DIR-ийг түүн рүү заа (жишээ: /data/segments).
# Файл алга болсон бол stream автоматаар Telegram руу буцна.

SEGMENT_DIR = Path(os.getenv("SEGMENT_DIR") or (Path(__file__).resolve().parent / "video_segments"))
SEGMENT_START_SECONDS = int(os.getenv("SEGMENT_START_SECONDS", "240"))   # 4 мин
SEGMENT_END_SECONDS = int(os.getenv("SEGMENT_END_SECONDS", "600"))       # 10 мин
SEGMENT_MAX_BYTES = int(os.getenv("SEGMENT_MAX_MB", "500")) * 1024 * 1024
SEGMENT_READ_CHUNK = 256 * 1024
# SEGMENT_DIR-ийн нийт дээд хэмжээ. Хэтрэх гэвэл хамгийн удаан ашиглаагүй
# segment-ээс нь устгана (устгагдсан видео Telegram-аас тоглосоор байна).
SEGMENT_DIR_MAX = int(float(os.getenv("SEGMENT_DIR_MAX_GB", "40")) * 1024 ** 3)
_segment_lock = threading.Lock()


def _segment_make_room(need):
    """SEGMENT_DIR-д need байт багтаахын тулд хуучин segment-үүдийг устгана. Багтвал True."""
    if need > SEGMENT_DIR_MAX:
        return False
    files = []
    total = 0
    for p in SEGMENT_DIR.glob("*.bin"):
        try:
            st = p.stat()
        except OSError:
            continue
        files.append((st.st_mtime, st.st_size, p))
        total += st.st_size
    files.sort()  # mtime — хамгийн удаан ашиглаагүй нь эхэнд
    for _, size, p in files:
        if total + need <= SEGMENT_DIR_MAX:
            break
        try:
            p.unlink()
            total -= size
            print(f"[SEGMENT EVICT] {p.name} {size / 1024 / 1024:.1f} MB (дискний хязгаар)")
        except OSError:
            pass
    return total + need <= SEGMENT_DIR_MAX


def _segment_path(seg):
    name = os.path.basename(str((seg or {}).get("file") or ""))
    return SEGMENT_DIR / name if name else None


def cache_video_segment_to_disk(file_path, file_size, duration, channel_id, message_id,
                                start_sec=SEGMENT_START_SECONDS, end_sec=SEGMENT_END_SECONDS):
    """
    [start_sec, end_sec] хэсгийг диск рүү хуулна. Амжилттай бол Mongo-д хадгалах
    dict, үгүй бол None. Алдаа нь upload-ыг унагахгүй.
    """
    try:
        file_size = int(file_size)
        duration = float(duration or 0)
        start_sec, end_sec = float(start_sec), float(end_sec)
        if duration <= 0 or start_sec >= duration or end_sec <= start_sec:
            print(f"[SEGMENT] skipped: duration={duration} start={start_sec} end={end_sec}")
            return None

        end_sec = min(end_sec, duration)
        bps = file_size / duration
        # VBR-ийн хэлбэлзэлд хоёр талд нь 5% нөөц
        start_b = max(0, int(bps * start_sec * 0.95))
        end_b = min(file_size, int(bps * end_sec * 1.05))
        end_b = min(end_b, start_b + SEGMENT_MAX_BYTES)
        if end_b <= start_b:
            return None

        SEGMENT_DIR.mkdir(parents=True, exist_ok=True)
        name = f"{int(channel_id)}_{int(message_id)}_{start_b}.bin"
        path = SEGMENT_DIR / name
        part = path.with_suffix(".part")

        started = time.time()
        remaining = end_b - start_b
        # Lock: зэрэг upload хийхэд хоёулаа "багтана" гэж бодоод хязгаар давахаас сэргийлнэ
        with _segment_lock:
            if not _segment_make_room(end_b - start_b):
                print(f"[SEGMENT] skipped: SEGMENT_DIR_MAX ({SEGMENT_DIR_MAX / 1024 ** 3:.0f} GB) багтахгүй")
                return None
            with open(file_path, "rb") as src, open(part, "wb") as dst:
                src.seek(start_b)
                while remaining > 0:
                    chunk = src.read(min(4 * 1024 * 1024, remaining))
                    if not chunk:
                        break
                    dst.write(chunk)
                    remaining -= len(chunk)
            written = (end_b - start_b) - remaining
            if written <= 0:
                part.unlink(missing_ok=True)
                return None
            os.replace(part, path)

        print(
            f"[SEGMENT] {name} {start_sec / 60:.1f}–{end_sec / 60:.1f} мин "
            f"{written / 1024 / 1024:.1f} MB → {SEGMENT_DIR} in {time.time() - started:.1f}s"
        )
        return {"file": name, "start": start_b, "end": start_b + written}
    except Exception as e:
        print("❌ [SEGMENT] save failed:", repr(e))
        return None


def disk_segment_get(seg, start, end):
    """
    start нь segment дотор байвал (generator, шинэ_end) буцаана — end-ийг
    segment-ийн хил дээр таслана. Үгүй/файл алга бол None → Telegram.
    """
    if not seg:
        return None
    try:
        s, e = int(seg["start"]), int(seg["end"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (s <= start < e):
        return None

    path = _segment_path(seg)
    try:
        if path is None or path.stat().st_size != e - s:
            return None
        f = open(path, "rb")
        f.seek(start - s)
    except OSError:
        return None

    # Уншихад mtime-ийг шинэчилнэ → evict хийхэд "саяхан ашигласан" гэж тооцогдоно
    try:
        os.utime(path, None)
    except OSError:
        pass

    last = min(end, e - 1)

    def _gen(f=f, remaining=last - start + 1):
        try:
            while remaining > 0:
                chunk = f.read(min(SEGMENT_READ_CHUNK, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk
        finally:
            f.close()

    return _gen(), last


def disk_segment_delete(segs):
    """Video устгах үед диск дээрх segment файлуудыг устгана."""
    n = 0
    for seg in segs or []:
        path = _segment_path(seg)
        if not path:
            continue
        try:
            path.unlink()
            n += 1
        except OSError:
            pass
    if n:
        print(f"[SEGMENT DELETE] {n} файл устгагдлаа")
    return n


# =====================================================================
# TELEGRAM PREFETCH — R2 head тоглож байх хооронд дараагийн хэсгийг бэлдэнэ
# =====================================================================
# R2 → Telegram шилжих мөчид Telegram "хүйтэн" байдаг (channel/message хайх,
# файлын DC-тэй холбогдох) тул гацдаг. Head тоглож эхлэхэд head-ийн араас
# PREFETCH_BYTES-ийг background-д ДИСК рүү татаж, cache-уудыг халаана.
#
# RAM биш дискэнд хадгална (PREFETCH_DIR). Нийт хэмжээ PREFETCH_DISK_MAX-аас
# хэтрэхгүй — хэтрэх гэвэл хамгийн хуучнаас нь устгана. Render free plan-ийн
# диск түр зуурынх (restart/deploy-д устна) — cache тул асуудалгүй.

# Одоогоор УНТРААЛТТАЙ (оронд нь disk segment ашиглана). Асаах бол PREFETCH_ENABLED=1.
PREFETCH_ENABLED = os.getenv("PREFETCH_ENABLED", "0") == "1"
PREFETCH_BYTES = int(os.getenv("PREFETCH_MB", "20")) * 1024 * 1024
PREFETCH_DISK_MAX = int(float(os.getenv("PREFETCH_DISK_MAX_GB", "5")) * 1024 ** 3)
# Сүүлд ашигласнаас хойш хэдэн минут хадгалах (sliding). Ашиглах бүрт дахин сунгагдана.
PREFETCH_TTL = int(os.getenv("PREFETCH_TTL_MIN", str(24 * 60))) * 60
PREFETCH_WAIT = 8  # татаж дуусаагүй бол хэдэн секунд хүлээх
PREFETCH_READ_CHUNK = 256 * 1024
PREFETCH_DIR = Path(os.getenv("PREFETCH_DIR") or (Path(tempfile.gettempdir()) / "tg_prefetch"))

_prefetch = {}            # key -> entry
_prefetch_reserved = 0    # бүх entry-д нөөцөлсөн байт (татаж байгаа ч гэсэн)
_prefetch_lock = threading.Lock()
_prefetch_dir_ready = False


def _prefetch_prepare_dir():
    """Анх удаа: хавтсыг үүсгэж, өмнөх процессоос үлдсэн (бүртгэлгүй) файлуудыг устгана."""
    global _prefetch_dir_ready
    if _prefetch_dir_ready:
        return
    PREFETCH_DIR.mkdir(parents=True, exist_ok=True)
    for p in PREFETCH_DIR.glob("*"):
        try:
            p.unlink()
        except OSError:
            pass
    _prefetch_dir_ready = True


def _prefetch_remove_locked(key):
    """_prefetch_lock барьсан үед дуудна."""
    global _prefetch_reserved
    entry = _prefetch.pop(key, None)
    if not entry:
        return
    _prefetch_reserved -= entry["reserved"]
    for p in (entry["path"], entry["path"].with_suffix(".part")):
        try:
            p.unlink()
        except OSError:
            # Windows дээр уншиж байгаа файлыг устгаж болохгүй — дараа нь цэвэрлэгдэнэ
            pass


async def _prefetch_job(entry, channel_id, message_id, start, length):
    it = None
    part = entry["path"].with_suffix(".part")
    try:
        started = time.time()
        channel = await get_cached_telegram_channel(_client, channel_id)
        media = await get_cached_telegram_media(_client, channel, channel_id, message_id)

        aligned = (start // TELEGRAM_CHUNK_SIZE) * TELEGRAM_CHUNK_SIZE
        skip = start - aligned
        written = 0

        it = _client.iter_download(media, offset=aligned, request_size=TELEGRAM_CHUNK_SIZE)
        with open(part, "wb") as f:
            async for chunk in it:
                chunk = bytes(chunk)
                if skip:
                    if skip >= len(chunk):
                        skip -= len(chunk)
                        continue
                    chunk = chunk[skip:]
                    skip = 0
                chunk = chunk[:length - written]
                f.write(chunk)
                written += len(chunk)
                if written >= length:
                    break

        if written <= 0:
            raise RuntimeError("prefetch: өгөгдөл ирсэнгүй")

        os.replace(part, entry["path"])
        entry["size"] = written
        print(
            f"[PREFETCH] {channel_id}/{message_id} start={start:,} "
            f"{written / 1024 / 1024:.1f} MB → disk in {time.time() - started:.1f}s"
        )
    except Exception as e:
        print("❌ [PREFETCH] failed:", repr(e))
        entry["size"] = 0
        try:
            part.unlink()
        except OSError:
            pass
    finally:
        if it is not None:
            try:
                r = it.close()
                if asyncio.iscoroutine(r):
                    await r
            except Exception:
                pass
        entry["done"].set()


def telegram_prefetch_start(channel_id, message_id, start, length=PREFETCH_BYTES):
    """Background-д [start, start+length) хэсгийг диск рүү татаж эхлүүлнэ. Хүлээхгүй, давхардахгүй."""
    global _prefetch_reserved
    if not PREFETCH_ENABLED:
        return
    channel_id, message_id, start, length = int(channel_id), int(message_id), int(start), int(length)
    key = (channel_id, message_id, start)
    now = time.time()

    with _prefetch_lock:
        try:
            _prefetch_prepare_dir()
        except OSError as e:
            print("❌ [PREFETCH] dir error:", repr(e))
            return

        for k in [k for k, e in _prefetch.items() if e["expires"] <= now]:
            _prefetch_remove_locked(k)

        existing = _prefetch.get(key)
        if existing:
            if existing["done"].is_set() and existing["size"] <= 0:
                # Өмнөх татан авалт амжилтгүй болсон — TTL урт тул 1 өдөр хүлээлгүй дахин оролдоно
                _prefetch_remove_locked(key)
            else:
                existing["expires"] = now + PREFETCH_TTL
                return

        # Дискний дээд хязгаар: хамгийн удаан ашиглагдаагүйгээс нь эхлэн устгана (LRU)
        while _prefetch and _prefetch_reserved + length > PREFETCH_DISK_MAX:
            oldest = min(_prefetch, key=lambda k: _prefetch[k]["expires"])
            _prefetch_remove_locked(oldest)
        if _prefetch_reserved + length > PREFETCH_DISK_MAX:
            return

        entry = {
            "start": start,
            "path": PREFETCH_DIR / f"{channel_id}_{message_id}_{start}.bin",
            "size": 0,
            "reserved": length,
            "done": threading.Event(),
            "expires": now + PREFETCH_TTL,
        }
        _prefetch[key] = entry
        _prefetch_reserved += length

    try:
        ensure_started()
        asyncio.run_coroutine_threadsafe(
            _prefetch_job(entry, channel_id, message_id, start, length),
            _loop,
        )
    except Exception as e:
        print("❌ [PREFETCH] schedule failed:", repr(e))
        with _prefetch_lock:
            _prefetch_remove_locked(key)


def telegram_prefetch_get(channel_id, message_id, start, end):
    """
    Диск дээрх prefetch-ээс [start, end]-ийг (эсвэл байгаа хэсгийг нь) уншина.
    Олдвол (generator, шинэ_end) буцаана; үгүй бол None — дуудагч ердийн
    Telegram stream ашиглана. Файлыг response эхлэхээс өмнө нээнэ.
    """
    if not PREFETCH_ENABLED:
        return None
    channel_id, message_id = int(channel_id), int(message_id)

    # Зөвхөн start-ийг хамрах БОЛОМЖТОЙ entry-г авна: [e.start, e.start + reserved).
    # Үгүй бол prefetch-ийн гадна seek хийхэд татаж дуусахыг дэмий хүлээдэг байсан.
    with _prefetch_lock:
        entries = [
            e for (c, m, _), e in _prefetch.items()
            if c == channel_id and m == message_id
            and e["start"] <= start < e["start"] + e["reserved"]
        ]

    if not entries:
        print(f"[PREFETCH MISS] {channel_id}/{message_id} start={start:,}: prefetch entry алга → Telegram")

    for entry in entries:
        name = entry["path"].name
        if not entry["done"].is_set():
            print(f"[PREFETCH WAIT] {name} татаж дуусаагүй, {PREFETCH_WAIT}s хүлээнэ...")
            waited = time.time()
            if not entry["done"].wait(PREFETCH_WAIT):
                print(f"[PREFETCH MISS] {name} {PREFETCH_WAIT}s-д дуусаагүй → Telegram")
                continue
            print(f"[PREFETCH WAIT] {name} бэлэн болсон ({time.time() - waited:.1f}s хүлээв)")
        s, size = entry["start"], entry["size"]
        if size <= 0 or start >= s + size:
            print(
                f"[PREFETCH MISS] {name} хамрахгүй: start={start:,} "
                f"prefetch=[{s:,}-{s + size - 1:,}] → Telegram"
            )
            continue
        last = min(end, s + size - 1)

        try:
            f = open(entry["path"], "rb")
            f.seek(start - s)
        except OSError as e:
            print(f"[PREFETCH MISS] {name} нээж чадсангүй: {e!r} → Telegram")
            continue

        # Ашиглагдсан тул хугацааг сунгана
        with _prefetch_lock:
            entry["expires"] = time.time() + PREFETCH_TTL

        file_from, file_to = start - s, last - s
        print(
            f"[PREFETCH READ] {name} файл доторх байт={file_from:,}-{file_to:,} "
            f"/ {size:,} ({file_from * 100 // size}%→{(file_to + 1) * 100 // size}%) "
            f"| видеоны байт={start:,}-{last:,} | {(last - start + 1) / 1024 / 1024:.2f} MB"
        )

        def _gen(f=f, remaining=last - start + 1, name=name, file_from=file_from):
            total = remaining
            sent = 0
            started = time.time()
            try:
                while remaining > 0:
                    chunk = f.read(min(PREFETCH_READ_CHUNK, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    sent += len(chunk)
                    yield chunk
            finally:
                f.close()
                elapsed = max(time.time() - started, 1e-6)
                state = "дууссан" if sent >= total else "тасарсан"
                print(
                    f"[PREFETCH DONE] {name} {state}: файлын байт={file_from:,}-{file_from + sent - 1:,} "
                    f"илгээв {sent / 1024 / 1024:.2f}/{total / 1024 / 1024:.2f} MB "
                    f"in {elapsed:.2f}s ({sent / elapsed / 1024 / 1024:.1f} MB/s)"
                )

        return _gen(), last

    return None


# Анхааруулга: Flask route-оос asyncio.run() ашиглаж Telegram дуудаж БОЛОХГҮЙ.
# _client нь background loop-д холбогдсон тул өөр loop-оос ашиглах, эсвэл
# disconnect() хийх нь бүх стримийг тасална. Үргэлж *_sync функц (run_tg) ашигла.