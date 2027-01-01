from flask import Flask, render_template, request, redirect, session, jsonify, send_file, url_for
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import check_password_hash
from werkzeug.utils import secure_filename
from sqlalchemy import inspect, text
import csv
import pandas as pd
from reportlab.pdfgen import canvas
from datetime import datetime, timedelta
from reportlab.lib.pagesizes import letter
from reportlab.lib import colors
from reportlab.lib.utils import ImageReader
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.graphics import renderPDF
import threading
import hmac
import io
import os
import json
import calendar
import re
import time
import secrets
import urllib.request
from urllib.parse import quote

app = Flask(__name__)

# NOTE: raised from 5MB -> 12MB. A single registration now uploads TWO
# files in the same request (passport photo + payment screenshot), each
# individually capped at 5MB on the frontend. The old 5MB limit applied
# to the WHOLE request, so two normal-sized files together could get
# silently rejected by Flask with a 413 error before your route code
# ever ran.
app.config['MAX_CONTENT_LENGTH'] = 12 * 1024 * 1024

if not os.path.exists("static/uploads"):
    os.makedirs("static/uploads")

if not os.path.exists("static/gallery"):
    os.makedirs("static/gallery")

if not os.path.exists("static/uploads/photos"):
    os.makedirs("static/uploads/photos")

app.secret_key = os.getenv("SECRET_KEY", "fallback123")

# Session cookie hardening.
#  - HttpOnly: page scripts can never read the login cookie.
#  - SameSite=Strict: the browser withholds the cookie on any request started
#    from another website. This matters here because several admin actions
#    (delete student, mark paid …) are plain GET links; with Lax or no setting,
#    a malicious page could trigger them just by getting an admin to click.
#  - Secure: only over HTTPS (switched on when PUBLIC_BASE_URL is https, or
#    FORCE_HTTPS=1), so local http development keeps working.
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Strict",
    SESSION_COOKIE_SECURE=(os.getenv("PUBLIC_BASE_URL", "").startswith("https://") or os.getenv("FORCE_HTTPS") == "1"),
)

# ---------------- DATABASE ----------------
db_url = os.getenv("DATABASE_URL")

print("DB URL:", db_url)   # ✅ DEBUG

if not db_url:
    print("❌ DATABASE_URL still not found")
    db_url = "sqlite:///fallback.db"   # TEMP fallback

if db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql://", 1)

app.config['SQLALCHEMY_DATABASE_URI'] = db_url
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db = SQLAlchemy(app)


# ======================================================================
# FILE STORAGE — Cloudinary when configured, local disk otherwise
# ======================================================================
# Why this exists: on hosts like Railway/Render the disk is wiped on every
# redeploy, so anything saved to static/uploads (payment proofs, student
# photos, gallery images) silently disappears. Cloudinary keeps files
# permanently. Set CLOUDINARY_URL on your host to switch it on; until then
# everything keeps working on local disk exactly as before, so you can
# deploy this code first and switch over afterwards.
try:
    import cloudinary
    import cloudinary.uploader
    import cloudinary.utils
except ImportError:          # package not installed yet -> stay on local disk
    cloudinary = None

PRIVATE_PREFIX = "cld-auth:"     # DB value for a private Cloudinary asset: "cld-auth:<public_id>"
LOCAL_DIRS = {"photo": "uploads/photos/", "proof": "uploads/", "gallery": "gallery/"}

ALLOWED_IMAGE_EXT = {"png", "jpg", "jpeg", "webp"}
ALLOWED_GALLERY_IMAGE_EXT = {"png", "jpg", "jpeg", "webp", "gif"}
ALLOWED_VIDEO_EXT = {"mp4", "mov", "webm"}


class StorageError(Exception):
    """Raised when a file can't be saved, with a message safe to show."""


def cloud_enabled():
    return cloudinary is not None and bool(os.getenv("CLOUDINARY_URL"))


def validate_upload(file_storage, allowed, label, kinds_text, max_mb=5, verify_image=False):
    """Returns an error message, or None when the file is fine. Whitelisting
    the extension matters even with Cloudinary: on the local-disk fallback,
    anything saved under static/ is served back to browsers as-is, so a
    renamed .html file would otherwise be a stored-XSS hole."""
    name = file_storage.filename or ""
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in allowed:
        return f"{label} must be {kinds_text}."

    file_storage.stream.seek(0, os.SEEK_END)
    size = file_storage.stream.tell()
    file_storage.stream.seek(0)
    if size > max_mb * 1024 * 1024:
        return f"{label} must be under {max_mb} MB."

    if verify_image:
        try:
            from PIL import Image
        except ImportError:
            return None
        try:
            Image.open(file_storage.stream).verify()
        except Exception:
            return f"{label} isn't a valid image."
        finally:
            file_storage.stream.seek(0)
    return None


def _unique_name(original):
    # timestamp + random bits: two students uploading "image.png" no longer
    # overwrite each other's file (which the old plain-filename scheme did).
    return f"{int(time.time())}_{secrets.token_hex(4)}_{secure_filename(original) or 'file'}"


def store_private_image(file_storage, folder, kind):
    """Student photos and payment proofs. Returns the value to keep in the DB.
    On Cloudinary these are type='authenticated': NOT reachable by a plain
    URL — every view goes through a signed link only this server can make."""
    if cloud_enabled():
        try:
            res = cloudinary.uploader.upload(
                file_storage.stream, folder=f"aak/{folder}", resource_type="image",
                type="authenticated", unique_filename=True, overwrite=False)
        except Exception as e:
            print("Cloudinary upload failed:", e)
            raise StorageError("We couldn't save the file right now — please try again in a moment.")
        return PRIVATE_PREFIX + res["public_id"]

    name = _unique_name(file_storage.filename)
    subdir = LOCAL_DIRS[kind]
    os.makedirs(f"static/{subdir}", exist_ok=True)
    file_storage.save(f"static/{subdir}{name}")
    return name


def video_thumb_from_url(url):
    """Cloudinary can render a still frame of any video by changing the
    extension to .jpg — gives the gallery a real thumbnail for videos."""
    if not url or "/video/upload/" not in url:
        return None
    base = url.rpartition(".")[0] or url
    return base.replace("/video/upload/", "/video/upload/so_0,w_800,c_fill/", 1) + ".jpg"


def store_public_media(file_storage, resource_type):
    """Gallery photos/videos (public by design). Returns (value, thumbnail)."""
    if cloud_enabled():
        try:
            res = cloudinary.uploader.upload(
                file_storage.stream, folder="aak/gallery", resource_type=resource_type,
                type="upload", unique_filename=True, overwrite=False)
        except Exception as e:
            print("Cloudinary upload failed:", e)
            raise StorageError("We couldn't upload that file right now — please try again.")
        url = res["secure_url"]
        return url, (video_thumb_from_url(url) if resource_type == "video" else None)

    name = _unique_name(file_storage.filename)
    os.makedirs("static/gallery", exist_ok=True)
    file_storage.save(f"static/gallery/{name}")
    return name, None


def media_url(value, kind="gallery", w=None):
    """Turn whatever is stored in the DB into a URL a browser can load.
    Used from templates, so templates never need to know where a file lives:
      'cld-auth:<id>'  -> freshly signed private Cloudinary link
      'https://...'    -> Cloudinary public URL (optionally resized with w=)
      'photo123.jpg'   -> old-style file on local disk (existing records)"""
    if not value:
        return ""
    if value.startswith(PRIVATE_PREFIX):
        if cloudinary is None:
            return ""
        url, _ = cloudinary.utils.cloudinary_url(
            value[len(PRIVATE_PREFIX):], type="authenticated", resource_type="image",
            sign_url=True, secure=True)
        return url
    if value.startswith("http"):
        if w and "/image/upload/" in value:
            # resize on Cloudinary's side: a phone photo is 3-5 MB, a grid
            # tile only needs ~600px — huge difference on mobile data.
            return value.replace("/image/upload/", f"/image/upload/w_{int(w)},c_limit,q_auto,f_auto/", 1)
        return value
    return url_for("static", filename=LOCAL_DIRS.get(kind, "") + value)


def media_url_abs(value, kind="gallery"):
    """Like media_url but always absolute — needed inside emails."""
    url = media_url(value, kind)
    return public_base_url() + url if url.startswith("/") else url


def load_image_reader(value, kind="photo"):
    """For the certificate PDF: fetch a stored image as a reportlab
    ImageReader. Returns None on ANY problem — a slow or unreachable
    image host must never stop a certificate from being produced."""
    if not value:
        return None
    try:
        if value.startswith(PRIVATE_PREFIX) or value.startswith("http"):
            with urllib.request.urlopen(media_url(value, kind), timeout=8) as resp:
                data = resp.read(6 * 1024 * 1024 + 1)
            if len(data) > 6 * 1024 * 1024:
                return None
            return ImageReader(io.BytesIO(data))
        path = f"static/{LOCAL_DIRS.get(kind, '')}{value}"
        return ImageReader(path) if os.path.exists(path) else None
    except Exception as e:
        print("Could not load image for certificate:", e)
        return None


def _public_id_from_url(url):
    m = re.search(r"/(image|video)/upload/(?:v\d+/)?(.+)$", url)
    if not m:
        return None, None
    resource_type, rest = m.group(1), m.group(2)
    rest = re.sub(r"\.[A-Za-z0-9]+$", "", rest)      # public_id has no extension
    return rest, resource_type


def delete_stored(value, kind="gallery"):
    """Remove a stored file (best effort — a failed cleanup must never break
    the action that triggered it). Also means a deleted student's payment
    proof and photo are really gone, not left sitting on a server."""
    if not value:
        return
    try:
        if value.startswith(PRIVATE_PREFIX):
            if cloud_enabled():
                cloudinary.uploader.destroy(value[len(PRIVATE_PREFIX):], type="authenticated",
                                            resource_type="image", invalidate=True)
        elif value.startswith("http"):
            if cloud_enabled() and "res.cloudinary.com" in value:
                public_id, rtype = _public_id_from_url(value)
                if public_id:
                    cloudinary.uploader.destroy(public_id, resource_type=rtype, invalidate=True)
        else:
            path = f"static/{LOCAL_DIRS.get(kind, '')}{value}"
            if os.path.exists(path):
                os.remove(path)
    except Exception as e:
        print("Cleanup failed (ignored):", e)


# Seats per gender in every batch. One place to change it (it was a literal 3 in six places).
SEATS_PER_GENDER = 3


# ---------------- GALLERY TAXONOMY (fixed, not admin-editable) ----------------
# Replaces the old open-ended Category CRUD system. A small, stable list
# defined by the hospital's own structure doesn't need per-category
# add/edit/delete — it needs to just be right, once. Category keys (left)
# are what's actually stored on Gallery.category; labels/icons are what
# the UI shows.
GALLERY_TAXONOMY = {
    "hospital": {
        "label": "Hospital Infrastructure", "icon": "🏥",
        "subcategories": ["Building", "OPD", "IPD", "Pharmacy"],
    },
    "doctors": {
        "label": "Doctors & Faculty", "icon": "👨‍⚕️",
        "subcategories": ["Doctors", "Faculty", "Clinical Training"],
    },
    "panchakarma": {
        "label": "Panchakarma", "icon": "🌿",
        "subcategories": ["Vamana", "Virechana", "Basti", "Therapies"],
    },
    "internship": {
        "label": "Internship & Students", "icon": "🎓",
        "subcategories": ["Interns", "Practical Sessions", "Student Activities"],
    },
    "events": {
        "label": "Events & Workshops", "icon": "🎉",
        "subcategories": ["Seminars", "Workshops", "Conferences"],
    },
}


# ---------------- MODELS ----------------
class Category(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), unique=True, nullable=False)
    icon = db.Column(db.String(10), default='🖼️')
    is_active = db.Column(db.Boolean, default=True)
    display_order = db.Column(db.Integer, default=0)


class Event(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    event_date = db.Column(db.String(20))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class Gallery(db.Model):
    id = db.Column(db.Integer, primary_key=True)

    category = db.Column(db.String(50))          # legacy string category — kept for backward compatibility
    title = db.Column(db.String(200))
    image = db.Column(db.String(255))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    media_type = db.Column(db.String(10), default='photo')   # 'photo' | 'video' | 'youtube'
    description = db.Column(db.Text)
    subcategory = db.Column(db.String(100))       # e.g. "Vamana" within category "panchakarma"
    category_id = db.Column(db.Integer, db.ForeignKey('category.id'))
    batch_id = db.Column(db.Integer, db.ForeignKey('batch.id'))
    event_id = db.Column(db.Integer, db.ForeignKey('event.id'))
    external_url = db.Column(db.String(500))
    thumbnail = db.Column(db.String(255))
    featured = db.Column(db.Boolean, default=False)
    is_visible = db.Column(db.Boolean, default=True)
    display_order = db.Column(db.Integer, default=0)
    is_archived = db.Column(db.Boolean, default=False)

    category_ref = db.relationship('Category', backref='media')
    batch_ref = db.relationship('Batch', backref='media')
    event_ref = db.relationship('Event', backref='media')


class Batch(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    start_date = db.Column(db.String(20))
    end_date = db.Column(db.String(20))
    capacity = db.Column(db.Integer, default=6)            # TOTAL seats = male_capacity + female_capacity (kept in step automatically)
    male_capacity = db.Column(db.Integer, default=SEATS_PER_GENDER)
    female_capacity = db.Column(db.Integer, default=SEATS_PER_GENDER)
    filled_slots = db.Column(db.Integer, default=0)
    is_active = db.Column(db.Boolean, default=True)


class Student(db.Model):
    id = db.Column(db.Integer, primary_key=True)

    name = db.Column(db.String(100))
    email = db.Column(db.String(100))
    phone = db.Column(db.String(20))

    age = db.Column(db.Integer)
    dob = db.Column(db.String(20))   # source of truth going forward; age is derived from this
    college = db.Column(db.String(100))

    pincode = db.Column(db.String(10))
    state = db.Column(db.String(100))
    district = db.Column(db.String(100))
    place = db.Column(db.String(100))

    batch_id = db.Column(db.Integer)
    gender = db.Column(db.String(10))
    seat = db.Column(db.String(10))
    transaction_id = db.Column(db.String(100))
    payment_proof = db.Column(db.String(200))
    photo = db.Column(db.String(255))
    payment_status = db.Column(db.String(20), default="Pending")
    application_status = db.Column(db.String(20), default="Pending")
    completion_status = db.Column(db.String(20), default="In Progress")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)   # when they registered (NULL for older rows)
    cert_token = db.Column(db.String(40))   # random, unguessable id used ONLY in the certificate QR link
    cert_emailed_at = db.Column(db.DateTime)   # set once the certificate email was actually sent

    __table_args__ = (
        db.UniqueConstraint('batch_id', 'seat', name='uq_batch_seat'),
    )


class SiteStat(db.Model):
    """A tiny key-value table for counters that need to survive
    restarts/redeploys — starting with the homepage visit count, which
    was previously a plain Python variable (`visits = 0`) that reset
    to zero every time the app restarted, losing the real count."""
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(50), unique=True, nullable=False)
    value = db.Column(db.Integer, default=0)


app.jinja_env.globals["media_url"] = media_url


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")      # browsers must trust our declared file types
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")          # other sites can't frame our pages (clickjacking)
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    # Never let a browser/proxy keep admin pages: after logout, the Back button
    # must not show student records. (Static files stay cacheable.)
    if (session.get("admin") or request.path.startswith("/admin")) and not request.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.template_filter("ist")
def ist_filter(dt, fmt="%d %b %Y, %I:%M %p"):
    """Times are stored in UTC; the hospital is in India, so show IST."""
    return (dt + timedelta(hours=5, minutes=30)).strftime(fmt) + " IST" if dt else ""


class LoginAttempt(db.Model):
    """One row per FAILED admin login, used to slow down password guessing.
    Stored in the database (not in memory) so the limit still holds when the
    host runs several worker processes."""
    id = db.Column(db.Integer, primary_key=True)
    ip = db.Column(db.String(64), index=True)
    username = db.Column(db.String(100))
    at = db.Column(db.DateTime, default=datetime.utcnow, index=True)


# ======================================================================
# BATCH SEATS — each gender has its own capacity
# ======================================================================
MAX_SEATS_PER_GENDER = 100
RECENT_BATCH_DAYS = 30        # an ended batch stays on the main dashboard this long (certificates are issued after it ends)


def batch_caps(batch):
    """(male_capacity, female_capacity), tolerant of old rows that have NULLs."""
    m = batch.male_capacity if batch.male_capacity is not None else SEATS_PER_GENDER
    f = batch.female_capacity if batch.female_capacity is not None else SEATS_PER_GENDER
    return m, f


def is_overflow_seat(seat):
    """MX1 / FX1 … are the extra seats an admin adds beyond a full batch.
    They must NOT use up a regular seat — otherwise raising a batch's
    capacity later would look 'taken' by someone who is sitting in MX1."""
    return bool(seat) and seat[:2] in ("MX", "FX")


def regular_taken(students):
    """(male, female) counted against capacity: everyone except overflow seats."""
    male = sum(1 for s in students if s.gender == "Male" and not is_overflow_seat(s.seat))
    female = sum(1 for s in students if s.gender == "Female" and not is_overflow_seat(s.seat))
    return male, female


def batch_seat_summary(batch, students=None):
    """One place that answers 'how many seats are there and how many are left?'"""
    if students is None:
        students = Student.query.filter_by(batch_id=batch.id).all()
    male_cap, female_cap = batch_caps(batch)
    male_taken, female_taken = regular_taken(students)
    return {
        "male_cap": male_cap, "female_cap": female_cap,
        "male_taken": male_taken, "female_taken": female_taken,
        "male_left": max(0, male_cap - male_taken), "female_left": max(0, female_cap - female_taken),
    }


def seat_ids_for(batch):
    male_cap, female_cap = batch_caps(batch)
    return [f"M{n}" for n in range(1, male_cap + 1)] + [f"F{n}" for n in range(1, female_cap + 1)]


def apply_batch_update(batch, start, end, male_cap, female_cap):
    """Validate and apply an edit to a batch. Returns an error message, or None
    on success. The rules that protect existing students:
      • dates must be real, end not before start, and not overlap another batch
      • capacities are whole numbers 0–100 with at least one seat in total
      • a capacity can never drop below the seats already booked — raising is
        always allowed, lowering only down to the highest booked seat"""
    try:
        male_cap, female_cap = int(male_cap), int(female_cap)
    except (TypeError, ValueError):
        return "Capacity must be a whole number."
    if not (0 <= male_cap <= MAX_SEATS_PER_GENDER and 0 <= female_cap <= MAX_SEATS_PER_GENDER):
        return f"Each capacity must be between 0 and {MAX_SEATS_PER_GENDER}."
    if male_cap + female_cap < 1:
        return "A batch needs at least one seat."

    try:
        start_dt = datetime.strptime(start, "%Y-%m-%d")
        end_dt = datetime.strptime(end, "%Y-%m-%d")
    except (TypeError, ValueError):
        return "Please enter valid start and end dates."
    if end_dt < start_dt:
        return "The end date can't be before the start date."
    for other in Batch.query.filter(Batch.id != batch.id).all():
        try:
            o_start = datetime.strptime(other.start_date, "%Y-%m-%d")
            o_end = datetime.strptime(other.end_date, "%Y-%m-%d")
        except Exception:
            continue
        if not (end_dt <= o_start or start_dt >= o_end):
            return f"These dates overlap another batch ({other.start_date} → {other.end_date})."

    students = Student.query.filter_by(batch_id=batch.id).all()
    for prefix, gender, cap, label in (("M", "Male", male_cap, "male"), ("F", "Female", female_cap, "female")):
        highest, count = 0, 0
        for s_ in students:
            if s_.gender != gender or is_overflow_seat(s_.seat):
                continue
            count += 1
            m = re.fullmatch(prefix + r"(\d+)", s_.seat or "")
            if m:
                highest = max(highest, int(m.group(1)))
        need = max(highest, count)
        if cap < need:
            return f"Can't reduce {label} seats to {cap}: {label} seat {prefix}{highest or need} is already booked (minimum is {need})."

    batch.start_date, batch.end_date = start, end
    batch.male_capacity, batch.female_capacity = male_cap, female_cap
    batch.capacity = male_cap + female_cap
    return None


# ---------------- ADMIN LOGIN ----------------
ADMIN_USER = "Tukaram"                  # used only until ADMIN_USER is set in the environment
_LEGACY_ADMIN_PASS = "#Samhita@1414"    # used only until ADMIN_PASS_HASH / ADMIN_PASS is set
# ⚠ To move off the built-in login, set on your host:
#     ADMIN_USER=<your username>
#     ADMIN_PASS_HASH=<output of: python -c "from werkzeug.security import generate_password_hash as g; print(g('YourNewPassword'))">
#   As soon as ADMIN_PASS_HASH (or ADMIN_PASS) is set, the built-in password above stops working,
#   and you can delete it from this file.

LOGIN_WINDOW = timedelta(minutes=15)
LOGIN_MAX_PER_USER = 5      # failed attempts per (address, username) inside the window
LOGIN_MAX_PER_IP = 20       # failed attempts per address across all usernames


def client_ip():
    """The visitor's address. Behind your host's proxy the real address is the
    LAST entry of X-Forwarded-For (the one our own proxy wrote; earlier entries
    can be forged by the visitor). Set TRUST_PROXY=0 if the app is NOT behind a proxy."""
    ip = request.remote_addr or "unknown"
    if os.getenv("TRUST_PROXY", "1") == "1":
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded.strip():
            ip = forwarded.split(",")[-1].strip() or ip
    return ip[:64]


def _same(a, b):
    return hmac.compare_digest((a or "").encode(), (b or "").encode())


def admin_credentials_ok(username, password):
    """Constant-time check. Both parts are always evaluated so response time
    does not reveal whether the username was right."""
    user_ok = _same(username, os.getenv("ADMIN_USER", ADMIN_USER))
    pass_hash = os.getenv("ADMIN_PASS_HASH")
    if pass_hash:
        try:
            pass_ok = check_password_hash(pass_hash, password or "")
        except Exception:
            pass_ok = False
    elif os.getenv("ADMIN_PASS"):
        pass_ok = _same(password, os.getenv("ADMIN_PASS"))
    else:
        pass_ok = _same(password, _LEGACY_ADMIN_PASS)
    return user_ok and pass_ok


def login_wait_minutes(ip, username):
    """0 if the visitor may try; otherwise roughly how many minutes to wait."""
    now = datetime.utcnow()
    since = now - LOGIN_WINDOW
    base = LoginAttempt.query.filter(LoginAttempt.ip == ip, LoginAttempt.at >= since)
    per_ip = base.count()
    per_user = base.filter(LoginAttempt.username == username).count()
    if per_ip >= LOGIN_MAX_PER_IP or per_user >= LOGIN_MAX_PER_USER:
        oldest = base.order_by(LoginAttempt.at.asc()).first()
        remaining = (oldest.at + LOGIN_WINDOW - now).total_seconds() if oldest else 60
        return max(1, int(remaining // 60) + 1)
    return 0


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = (request.form.get('username') or '').strip()
        password = request.form.get('password') or ''
        ip = client_ip()
        key = username.lower()[:100]

        wait = login_wait_minutes(ip, key)
        if wait:
            return f"Too many failed attempts. Please wait about {wait} minute(s) and try again.", 429

        if admin_credentials_ok(username, password):
            LoginAttempt.query.filter_by(ip=ip, username=key).delete()
            db.session.commit()
            session.clear()              # brand-new session on login (prevents session fixation)
            session['admin'] = True
            return redirect('/admin')

        db.session.add(LoginAttempt(ip=ip, username=key))
        LoginAttempt.query.filter(LoginAttempt.at < datetime.utcnow() - timedelta(days=1)).delete()
        db.session.commit()
        return "Invalid Credentials ❌"

    return render_template("login.html")


@app.route('/logout')
def logout():
    session.clear()
    return redirect('/')


@app.route("/check_status", methods=["POST"])
def check_status():
    data = request.get_json()
    query = data.get("query")

    student = Student.query.filter(
        (Student.phone == query) |
        (Student.name.ilike(f"%{query}%"))
    ).first()

    if not student:
        return {"status": "Not Found"}

    return {"status": student.application_status}


# ---------------- REGISTER ----------------
@app.route('/register', methods=['GET', 'POST'])
def register():

    if request.method == 'GET':
        return render_template("register.html", batches=prepare_batches())

    try:
        data = request.form
        file = request.files.get('payment_proof')
        photo_file = request.files.get("student_photo")

        # Check the files up front (cheap, nothing stored yet) ...
        if photo_file and photo_file.filename:
            error = validate_upload(photo_file, ALLOWED_IMAGE_EXT, "Photo", "a JPG, PNG or WEBP image", verify_image=True)
            if error:
                return error
        if file and file.filename:
            error = validate_upload(file, ALLOWED_IMAGE_EXT, "Payment screenshot", "a JPG, PNG or WEBP image")
            if error:
                return error

        seat = data.get('selected_seat')
        if not seat:
            return "Please select a seat"
        gender = data.get('gender')

        # The seat picker is only a convenience in the browser — enforce the rules
        # here too. Without this a hand-made request could book a seat that doesn't
        # exist, or one reserved for the other gender.
        if gender not in ("Male", "Female"):
            return "Please select your gender"
        if not re.fullmatch(r"[MF]\d{1,3}", seat) or seat[0] != gender[0]:
            return "Invalid seat selection — please choose one of the seats shown for your gender"

        batch_id_str = data.get('batch_id')
        if not batch_id_str:
            return "Please select a batch"

        batch_id = int(batch_id_str)
        batch = db.session.get(Batch, batch_id)
        if not batch:
            return "Invalid batch"

        # Seats come from THIS batch's own male/female capacities.
        seats_info = batch_seat_summary(batch)
        if seats_info["male_left"] == 0 and seats_info["female_left"] == 0:
            return "Batch is full"
        cap_for_gender = seats_info["male_cap"] if gender == "Male" else seats_info["female_cap"]
        if int(seat[1:]) < 1 or int(seat[1:]) > cap_for_gender:
            return "Invalid seat selection — please choose one of the seats shown for your gender"
        if gender == "Male" and seats_info["male_left"] == 0:
            return "No seats available for Male"
        if gender == "Female" and seats_info["female_left"] == 0:
            return "No seats available for Female"

        # The form shows the date of birth as dd/mm/yyyy. Keep it (as an ISO date)
        # and work the age out here on the server, so it can't be mistyped or
        # drift. The browser's "23 Yrs" text is only a fallback for a missing DOB.
        dob_iso = None
        raw_dob = (data.get('dob') or '').strip()
        for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(raw_dob, fmt)
            except ValueError:
                continue
            if parsed.date() <= datetime.today().date():       # a birth date in the future is nonsense
                dob_iso = parsed.strftime("%Y-%m-%d")
            break

        age = calculate_age_from_dob(dob_iso) if dob_iso else None
        if age is None:
            try:
                age = int(data.get('age', '0').replace(" Yrs", "").strip())
            except Exception:
                age = 0

        existing_seat = Student.query.filter_by(batch_id=batch.id, seat=seat).first()
        if existing_seat:
            return f"Seat {seat} already booked"

        # ... and only store them now that the batch and seat have checked
        # out, so a rejected registration never leaves stray uploads behind.
        filename = photo_filename = None
        try:
            if file and file.filename:
                filename = store_private_image(file, "payment_proofs", "proof")
            if photo_file and photo_file.filename:
                photo_filename = store_private_image(photo_file, "student_photos", "photo")
        except StorageError as e:
            delete_stored(filename, "proof")
            return str(e)

        student = Student(
            name=data.get('name'),
            email=data.get('email'),
            phone=data.get('phone'),
            age=age,
            dob=dob_iso,
            college=data.get('college'),
            pincode=data.get('pincode'),
            state=data.get('state'),
            district=data.get('district'),
            place=data.get('place'),
            batch_id=batch.id,
            seat=seat,
            gender=gender,
            transaction_id=data.get('transaction_id'),
            payment_proof=filename,
            photo=photo_filename,
            payment_status="Pending"
        )

        batch.filled_slots += 1
        db.session.add(student)

        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            batch.filled_slots -= 1
            delete_stored(filename, "proof")
            delete_stored(photo_filename, "photo")
            return f"Sorry, seat {seat} was just taken — please choose another"

        print("Saved Student ID:", student.id)

        application_id = f"AAK-{student.id:05d}"

        photo_block = ""
        if student.photo:
            photo_url = media_url_abs(student.photo, "photo")
            photo_block = f"""
            <div style="text-align:center;">
                <img src="{photo_url}" alt="Student Photo" width="120" height="140"
                    style="width:120px;height:140px;border-radius:10px;border:3px solid #cf9f45;object-fit:cover;">
            </div>
            <br>
            """

        email_message = f"""
        <html>
        <body style="font-family:Arial,sans-serif;background:#f4f8f4;padding:20px;">
        <div style="max-width:700px;margin:auto;background:white;padding:30px;border-radius:15px;border:1px solid #ddd;">
        <h2 style="text-align:center;color:#0f3a29;">🌿 Amrutha Aarogya Kendra</h2>
        <h3 style="text-align:center;color:#cf9f45;">Internship Application Received</h3>
        <p>Dear <b>{student.name}</b>,</p>
        <p>Thank you for applying for our Internship Program. Your application has been successfully received.</p>
        <div style="background:#e6f7ec;padding:15px;border-radius:10px;text-align:center;">
        <h3>Application ID</h3>
        <h2 style="color:#0f3a29;">{application_id}</h2>
        </div>
        <br>
        {photo_block}
        <table width="100%" cellpadding="8" style="border-collapse:collapse;">
        <tr><td><b>Applicant Name</b></td><td>{student.name}</td></tr>
        <tr><td><b>Email Address</b></td><td>{student.email}</td></tr>
        <tr><td><b>Mobile Number</b></td><td>{student.phone}</td></tr>
        <tr><td><b>Age</b></td><td>{student.age}</td></tr>
        <tr><td><b>Gender</b></td><td>{student.gender}</td></tr>
        <tr><td><b>College</b></td><td>{student.college}</td></tr>
        <tr><td><b>Place</b></td><td>{student.place}</td></tr>
        <tr><td><b>District</b></td><td>{student.district}</td></tr>
        <tr><td><b>State</b></td><td>{student.state}</td></tr>
        <tr><td><b>Pincode</b></td><td>{student.pincode}</td></tr>
        <tr><td><b>Selected Seat</b></td><td>{student.seat}</td></tr>
        <tr><td><b>Transaction ID</b></td><td>{student.transaction_id}</td></tr>
        <tr><td><b>Payment Status</b></td><td>{student.payment_status or 'Pending'}</td></tr>
        <tr><td><b>Application Status</b></td><td>Under Review</td></tr>
        </table>
        <hr>
        <p>Your application has been forwarded to our Internship Committee for verification.</p>
        <p>Once the verification process is completed, you will receive another email regarding your admission status.</p>
        <p>Please save your Application ID for future reference.</p>
        <hr>
        <p><b>Need Help?</b><br>📞 +91 97421 51414<br>📱 WhatsApp: +91 99168 03734</p>
        <p>Warm Regards,<br><b>Dr. Tukaram Umarani</b><br>Ayurvedacharya<br>Amrutha Aarogya Kendra Ayurvedic Hospital</p>
        </div>
        </body>
        </html>
        """

        threading.Thread(
            target=send_email,
            args=(student.email, "Training Application Received ✅", email_message)
        ).start()

        return redirect(f'/success/{student.id}')

    except Exception as e:
        db.session.rollback()
        print("REGISTER ERROR:", str(e))
        return f"ERROR: {str(e)}"


# ---------------- DEBUG (admin-only) ----------------
@app.route("/debug_students")
def debug_students():
    if not session.get('admin'):
        return redirect('/login')
    students = Student.query.all()
    return jsonify([
        {"id": s.id, "name": s.name, "batch_id": s.batch_id, "gender": s.gender, "seat": s.seat}
        for s in students
    ])


@app.route("/debug_batch/<int:batch_id>")
def debug_batch(batch_id):
    if not session.get('admin'):
        return redirect('/login')
    students = Student.query.filter_by(batch_id=batch_id).all()
    return jsonify([
        {"id": s.id, "name": s.name, "gender": s.gender, "seat": s.seat}
        for s in students
    ])


@app.route("/api/batches/<int:batch_id>/seats")
def get_batch_seats(batch_id):
    batch = Batch.query.get_or_404(batch_id)
    male_cap, female_cap = batch_caps(batch)

    seats = {}
    for n in range(1, male_cap + 1):
        seats[f"M{n}"] = {"gender": "Male", "booked": False}
    for n in range(1, female_cap + 1):
        seats[f"F{n}"] = {"gender": "Female", "booked": False}

    students = Student.query.filter_by(batch_id=batch_id).all()
    for student in students:
        if student.seat in seats:
            seats[student.seat]["booked"] = True

    summary = batch_seat_summary(batch, students)
    return jsonify({
        "batch_id": batch_id,
        "seats": seats,
        "male_available": summary["male_left"],
        "female_available": summary["female_left"],
        "male_capacity": male_cap,
        "female_capacity": female_cap,
    })


@app.route("/success/<int:student_id>")
def success(student_id):
    student = Student.query.get_or_404(student_id)
    application_id = f"AAK-{student.id:05d}"

    batch = db.session.get(Batch, student.batch_id) if student.batch_id else None
    batch_start_fmt = batch_end_fmt = None
    duration_days = None
    if batch and batch.start_date and batch.end_date:
        try:
            start_dt = datetime.strptime(batch.start_date, "%Y-%m-%d")
            end_dt = datetime.strptime(batch.end_date, "%Y-%m-%d")
            batch_start_fmt = start_dt.strftime("%d %b %Y")
            batch_end_fmt = end_dt.strftime("%d %b %Y")
            duration_days = (end_dt - start_dt).days + 1
        except ValueError:
            batch_start_fmt = batch.start_date
            batch_end_fmt = batch.end_date

    return render_template(
        "success.html",
        student=student,
        application_id=application_id,
        batch_start=batch_start_fmt,
        batch_end=batch_end_fmt,
        duration_days=duration_days,
        # ASSUMPTION: reporting date = batch start date. If the hospital
        # ever wants trainees to report a day early for orientation etc,
        # add a `reporting_date` column to Batch and pass that here
        # instead — everything downstream (the template) already reads
        # this as its own value, so that'd be a one-line change.
        reporting_date=batch_start_fmt,
    )


# ---------------- AI CHAT ----------------
def get_openai_client():
    """Created only when asked for, and only if a key is configured — so a
    missing key (or missing package) can no longer break the site at startup."""
    key = os.getenv("OPENAI_API_KEY")
    if not key:
        return None
    from openai import OpenAI
    return OpenAI(api_key=key)


CHAT_FALLBACK = "Sorry, I can't answer that right now. Please contact the hospital 📞 +91 97421 51414."


@app.route("/chat", methods=["POST"])
def chat():
    payload = request.get_json(silent=True) or {}
    user_msg = (payload.get("message") or "").strip()[:500]       # cap length: it costs money per character
    if not user_msg:
        return {"reply": "Please type your question."}

    client = get_openai_client()
    if client is None:
        return {"reply": CHAT_FALLBACK}
    try:
        response = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": "Answer ONLY from hospital training rules. If outside, say: Please contact hospital 📞"},
                {"role": "user", "content": user_msg},
            ],
        )
        return {"reply": response.choices[0].message.content}
    except Exception as e:
        print("Chat failed:", e)
        return {"reply": CHAT_FALLBACK}


# ---------------- ADMIN DASHBOARD ----------------
def _time_ago(dt):
    """'5 min ago' style text for the notification bell. Returns '' for
    students registered before timestamps existed, rather than guessing."""
    if not dt:
        return ""
    secs = int((datetime.utcnow() - dt).total_seconds())
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{secs // 60} min ago"
    if secs < 86400:
        return f"{secs // 3600} hr ago"
    return f"{secs // 86400} day{'s' if secs // 86400 > 1 else ''} ago"


def build_notifications(batches):
    """Real data for the admin bell — computed from actual students and
    batches, not hardcoded text. The browser decides what counts as
    'unseen' (it remembers the last student id you looked at)."""
    label = {b.id: f"{b.start_display} → {b.end_display}" for b in batches}
    recent = Student.query.order_by(Student.id.desc()).limit(40).all()

    students = []
    for s in recent:
        if s.completion_status == "Completed":
            stage = "completed"
        elif s.payment_status == "Paid":
            stage = "approved"
        else:
            stage = "pending"
        students.append({
            "id": s.id, "name": s.name or "Unnamed", "stage": stage,
            "batch_id": s.batch_id, "batch": label.get(s.batch_id, ""),
            "seat": s.seat or "", "ago": _time_ago(s.created_at),
        })

    low_seats = []
    for b in batches:
        if getattr(b, "has_ended", False):
            continue
        left = getattr(b, "male_left", 0) + getattr(b, "female_left", 0)
        if (b.male_cap + b.female_cap) > 0 and left <= 1:
            low_seats.append({"batch_id": b.id, "batch": label[b.id], "left": left})

    pending_total = Student.query.filter(Student.payment_status != "Paid").count()
    return {"students": students, "low_seats": low_seats, "pending_total": pending_total}


@app.route('/admin')
def admin():
    if not session.get('admin'):
        return redirect('/login')

    today = datetime.today()
    all_students = Student.query.all()
    by_batch = {}
    for st in all_students:                      # one query, grouped here (was one query per batch)
        by_batch.setdefault(st.batch_id, []).append(st)

    batches = []
    for b in Batch.query.all():
        try:
            start_dt = datetime.strptime(b.start_date, "%Y-%m-%d")
            end_dt = datetime.strptime(b.end_date, "%Y-%m-%d")
        except Exception:
            continue

        batch_students = by_batch.get(b.id, [])
        b.start_display = start_dt.strftime("%d-%b-%Y")
        b.end_display = end_dt.strftime("%d-%b-%Y")
        b.duration_days = (end_dt - start_dt).days + 1
        b.year, b.month = start_dt.year, start_dt.month
        b.filled_count = len(batch_students)
        b.filled_slots = b.filled_count          # display only (older admin.html reads this; never committed)

        # Past batches are no longer hidden. "Ended" = finished; "in_history" = finished
        # more than RECENT_BATCH_DAYS ago, so it moves off the main view into the
        # year/month browser. Recently ended batches stay on the main view because
        # that is exactly when students get completed and certificates are issued.
        b.has_ended = end_dt < today
        b.is_archived_batch = b.has_ended        # same flag the earlier admin page used
        b.in_history = end_dt < today - timedelta(days=RECENT_BATCH_DAYS)

        # Pending / Approved / Completed (see the workflow design notes)
        b.pending_students = [x for x in batch_students if x.payment_status != "Paid"]
        b.approved_students = [x for x in batch_students if x.payment_status == "Paid" and x.completion_status != "Completed"]
        b.completed_students = [x for x in batch_students if x.completion_status == "Completed"]

        info = batch_seat_summary(b, batch_students)
        b.male_cap, b.female_cap = info["male_cap"], info["female_cap"]
        b.male_left, b.female_left = info["male_left"], info["female_left"]
        b.male_taken, b.female_taken = info["male_taken"], info["female_taken"]
        batches.append(b)

    main = sorted([b for b in batches if not b.in_history], key=lambda b: b.start_date)
    history = sorted([b for b in batches if b.in_history], key=lambda b: b.start_date, reverse=True)
    batches = main + history

    return render_template(
        "admin.html",
        students=all_students,
        batches=batches,
        batch_years=sorted({b.year for b in batches}, reverse=True),
        media=Gallery.query.order_by(Gallery.id.desc()).all(),
        events=Event.query.order_by(Event.id.desc()).all(),
        taxonomy=GALLERY_TAXONOMY,
        taxonomy_json=json.dumps(GALLERY_TAXONOMY),
        notif_json=json.dumps(build_notifications(batches)),
    )


@app.route("/all_candidates")
def all_candidates():
    if not session.get('admin'):
        return redirect('/login')
    students = Student.query.order_by(Student.id.asc()).all()
    return render_template("all_candidates.html", students=students)


# ---------------- ADMIN: MANUALLY ADD STUDENT ----------------
def save_student_photo(photo_file):
    """Validate + store an admin-uploaded student photo. Returns (value, error).
    (None, None) means no photo was provided, which is allowed — the
    certificate and profile simply fall back gracefully without one."""
    if not photo_file or not photo_file.filename:
        return None, None
    error = validate_upload(photo_file, ALLOWED_IMAGE_EXT, "Photo", "a JPG, PNG or WEBP image", verify_image=True)
    if error:
        return None, error
    try:
        return store_private_image(photo_file, "student_photos", "photo"), None
    except StorageError as e:
        return None, str(e)


def _add_student_error(message):
    """Send the admin back to the form with a readable message, instead
    of dumping them on a blank page that only contains the error text."""
    return redirect("/admin?add_error=" + quote(message) + "#add-student")


def calculate_age_from_dob(dob_str, fmt="%Y-%m-%d"):
    """Single source of truth for age math, used wherever a DOB needs
    turning into an age (currently: manual student add). dob_str is
    whatever format the calling form's date input sends."""
    try:
        dob = datetime.strptime(dob_str, fmt)
    except (TypeError, ValueError):
        return None
    today = datetime.today()
    age = today.year - dob.year
    if (today.month, today.day) < (dob.month, dob.day):
        age -= 1
    return age


@app.route('/admin/add_student', methods=['POST'])
def admin_add_student():
    if not session.get('admin'):
        return redirect('/login')

    try:
        batch_id = int(request.form.get('batch_id'))
    except (TypeError, ValueError):
        return _add_student_error("Please choose a batch.")

    gender = request.form.get('gender')
    batch = db.session.get(Batch, batch_id)
    if not batch:
        return _add_student_error("That batch no longer exists.")
    if gender not in ("Male", "Female"):
        return _add_student_error("Please choose a gender.")

    photo_name, photo_error = save_student_photo(request.files.get('student_photo'))
    if photo_error:
        return _add_student_error(photo_error)

    prefix = 'MX' if gender == 'Male' else 'FX'
    existing_extra = Student.query.filter(
        Student.batch_id == batch_id,
        Student.seat.like(f'{prefix}%')
    ).count()
    seat_label = f"{prefix}{existing_extra + 1}"

    # DOB is the field of record; age is derived from it (never typed
    # directly), so it can never go stale or be mistyped.
    dob = request.form.get('dob')
    age = calculate_age_from_dob(dob) if dob else None

    payment_status = request.form.get('payment_status') or 'Pending'

    student = Student(
        name=request.form.get('name'),
        email=request.form.get('email'),
        phone=request.form.get('phone'),
        dob=dob,
        age=age,
        college=request.form.get('college'),
        batch_id=batch_id,
        gender=gender,
        seat=seat_label,
        photo=photo_name,
        payment_status=payment_status,
    )

    batch.filled_slots += 1
    db.session.add(student)
    db.session.commit()

    # Land the admin back on the batch they just added to, on the tab
    # the new student is sitting in — no hunting for them afterwards.
    stage = "approved" if payment_status == "Paid" else "pending"
    return redirect(f"/admin?open_batch={batch_id}&tab={stage}&added={student.id}#batches")


@app.route('/gallery_admin', methods=['GET', 'POST'])
def gallery_admin():
    if not session.get('admin'):
        return redirect('/login')
    if request.method == 'POST':
        category = request.form['category']
        title = request.form['title']
        file = request.files['image']

        error = validate_upload(file, ALLOWED_GALLERY_IMAGE_EXT, "Image", "a JPG, PNG, WEBP or GIF image",
                                max_mb=10, verify_image=True)
        if error:
            return error
        try:
            value, _thumb = store_public_media(file, "image")
        except StorageError as e:
            return str(e)

        img = Gallery(category=category, title=title, image=value)
        db.session.add(img)
        db.session.commit()

    images = Gallery.query.all()
    return render_template("gallery_admin.html", images=images)


# ---------------- MEDIA LIBRARY ----------------
@app.route('/admin/media/add', methods=['POST'])
def add_media():
    if not session.get('admin'):
        return jsonify({"status": "error", "message": "Not authorized"}), 403
    try:
        # Media type is auto-detected client-side from the file's MIME
        # type and sent as this field — the admin never has to pick it
        # from a dropdown.
        media_type = request.form.get('media_type', 'photo')
        title = request.form.get('title')

        category = request.form.get('category') or None          # e.g. "panchakarma"
        subcategory = request.form.get('subcategory') or None     # e.g. "Vamana"
        if category and category not in GALLERY_TAXONOMY:
            return jsonify({"status": "error", "message": "Unknown category"}), 400

        # Optional metadata — never required, tucked away in the UI
        batch_id = request.form.get('batch_id') or None
        event_id = request.form.get('event_id') or None
        external_url = request.form.get('external_url')

        filename = None
        thumbnail = None
        if media_type in ('photo', 'video'):
            file = request.files.get('file')
            if not file or not file.filename:
                return jsonify({"status": "error", "message": "Please choose a file to upload"}), 400
            if media_type == 'video':
                error = validate_upload(file, ALLOWED_VIDEO_EXT, "Video", "an MP4, MOV or WEBM video", max_mb=12)
            else:
                error = validate_upload(file, ALLOWED_GALLERY_IMAGE_EXT, "Image", "a JPG, PNG, WEBP or GIF image",
                                        max_mb=10, verify_image=True)
            if error:
                return jsonify({"status": "error", "message": error}), 400
            try:
                filename, thumbnail = store_public_media(file, 'video' if media_type == 'video' else 'image')
            except StorageError as e:
                return jsonify({"status": "error", "message": str(e)}), 502
        elif media_type == 'youtube':
            if not external_url:
                return jsonify({"status": "error", "message": "Please provide a YouTube URL"}), 400

        item = Gallery(
            media_type=media_type,
            title=title,
            category=category,
            subcategory=subcategory,
            image=filename,
            thumbnail=thumbnail,
            external_url=external_url if media_type == 'youtube' else None,
            batch_id=int(batch_id) if batch_id else None,
            event_id=int(event_id) if event_id else None,
            # Upload always lands visible and un-featured — "featured"
            # (show on homepage) is now a one-tap star toggle on the
            # already-uploaded card, done after the fact, not decided
            # under time pressure during upload.
            featured=False,
            is_visible=True,
            display_order=0,
        )
        db.session.add(item)
        db.session.commit()
        return jsonify({"status": "success", "id": item.id})

    except Exception as e:
        db.session.rollback()
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route('/admin/media/edit/<int:id>', methods=['POST'])
def edit_media(id):
    if not session.get('admin'):
        return jsonify({"status": "error", "message": "Not authorized"}), 403
    item = db.session.get(Gallery, id)
    if not item:
        return jsonify({"status": "error", "message": "Not found"}), 404
    try:
        item.title = request.form.get('title', item.title)
        category = request.form.get('category')
        subcategory = request.form.get('subcategory')
        if category:
            if category not in GALLERY_TAXONOMY:
                return jsonify({"status": "error", "message": "Unknown category"}), 400
            item.category = category
            item.subcategory = subcategory or None
        # Only touch the batch/event links if the caller actually sent
        # them — recategorizing a photo must not silently erase a link
        # someone set earlier.
        if 'batch_id' in request.form:
            batch_id = request.form.get('batch_id')
            item.batch_id = int(batch_id) if batch_id else None
        if 'event_id' in request.form:
            event_id = request.form.get('event_id')
            item.event_id = int(event_id) if event_id else None

        file = request.files.get('file')
        old_image = None
        if file and file.filename:
            if item.media_type == 'video':
                error = validate_upload(file, ALLOWED_VIDEO_EXT, "Video", "an MP4, MOV or WEBM video", max_mb=12)
            else:
                error = validate_upload(file, ALLOWED_GALLERY_IMAGE_EXT, "Image", "a JPG, PNG, WEBP or GIF image",
                                        max_mb=10, verify_image=True)
            if error:
                return jsonify({"status": "error", "message": error}), 400
            try:
                new_value, new_thumb = store_public_media(file, 'video' if item.media_type == 'video' else 'image')
            except StorageError as e:
                return jsonify({"status": "error", "message": str(e)}), 502
            old_image = item.image
            item.image = new_value
            item.thumbnail = new_thumb

        db.session.commit()
        delete_stored(old_image, "gallery")        # only after the new file is safely saved
        return jsonify({"status": "success"})
    except Exception as e:
        db.session.rollback()
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route('/admin/media/toggle/<int:id>/<field>')
def toggle_media_field(id, field):
    if not session.get('admin'):
        return redirect('/login')
    item = db.session.get(Gallery, id)
    if item:
        if field == 'featured':
            item.featured = not item.featured
        elif field == 'visible':
            item.is_visible = not item.is_visible
        elif field == 'archive':
            item.is_archived = not item.is_archived
        db.session.commit()
    return "ok"


@app.route('/admin/media/delete/<int:id>')
def delete_media(id):
    if not session.get('admin'):
        return redirect('/login')
    item = db.session.get(Gallery, id)
    if item:
        image = item.image
        db.session.delete(item)
        db.session.commit()
        delete_stored(image, "gallery")     # (video thumbnails are derived from the video itself)
    return "deleted"


@app.route('/admin/events/add', methods=['POST'])
def add_event():
    if not session.get('admin'):
        return redirect('/login')
    name = request.form.get('name', '').strip()
    event_date = request.form.get('event_date', '')
    if name:
        db.session.add(Event(name=name, event_date=event_date))
        db.session.commit()
    return "ok"


@app.route('/admin/events/delete/<int:id>')
def delete_event(id):
    if not session.get('admin'):
        return redirect('/login')
    e = db.session.get(Event, id)
    if e:
        Gallery.query.filter_by(event_id=e.id).update({Gallery.event_id: None})
        db.session.delete(e)
        db.session.commit()
    return "deleted"


@app.route('/seat_status')
def seat_status():
    data = {}
    batches = Batch.query.order_by(Batch.start_date).all()
    for b in batches:
        info = batch_seat_summary(b)
        data[b.id] = {"male_left": info["male_left"], "female_left": info["female_left"]}
    return jsonify(data)


@app.route('/add_batch', methods=['POST'])
def add_batch():
    if not session.get('admin'):
        return redirect('/login')

    start = request.form.get('start_date', '')
    end = request.form.get('end_date', '')

    # New form sends male_capacity + female_capacity. An older page that still
    # sends one total `capacity` is split evenly rather than rejected.
    if request.form.get('male_capacity') is not None or request.form.get('female_capacity') is not None:
        male_cap, female_cap = request.form.get('male_capacity', 0), request.form.get('female_capacity', 0)
    else:
        try:
            total = int(request.form.get('capacity', 0))
        except ValueError:
            total = 0
        male_cap, female_cap = (total + 1) // 2, total // 2

    new_batch = Batch(filled_slots=0)
    error = apply_batch_update(new_batch, start, end, male_cap, female_cap)   # same rules as editing (dates, overlap, limits)
    if error:
        return f"❌ {error}"
    db.session.add(new_batch)
    db.session.commit()
    return redirect('/admin')


@app.route('/admin/batch/<int:id>/update', methods=['POST'])
def update_batch(id):
    """Edit a batch's dates and its male/female capacity (the admin pop-up)."""
    if not session.get('admin'):
        return jsonify({"status": "error", "message": "Please log in again."}), 403
    batch = db.session.get(Batch, id)
    if not batch:
        return jsonify({"status": "error", "message": "Batch not found."}), 404
    data = request.get_json(silent=True) or {}
    error = apply_batch_update(batch, data.get("start_date"), data.get("end_date"),
                               data.get("male_capacity"), data.get("female_capacity"))
    if error:
        db.session.rollback()
        return jsonify({"status": "error", "message": error}), 400
    db.session.commit()
    info = batch_seat_summary(batch)
    return jsonify({"status": "ok", "capacity": batch.capacity, **info})


@app.route('/edit_batch', methods=['POST'])
def edit_batch_form():
    """Form-style edit (id, start_date, end_date, male_capacity, female_capacity) —
    the request an existing admin page sends. Same validation as the new
    pop-up, so it can no longer remove seats that are already booked."""
    if not session.get('admin'):
        return "Unauthorized", 401
    try:
        batch = db.session.get(Batch, int(request.form.get('id')))
    except (TypeError, ValueError):
        batch = None
    if not batch:
        return "Batch not found", 404
    error = apply_batch_update(batch, request.form.get('start_date'), request.form.get('end_date'),
                               request.form.get('male_capacity'), request.form.get('female_capacity'))
    if error:
        db.session.rollback()
        return error, 400
    db.session.commit()
    return "updated"


@app.route('/edit_batch/<int:id>/<start>/<end>/<int:cap>')
def edit_batch(id, start, end, cap):
    """Older link-style edit (one total capacity), kept for compatibility.
    The total is split evenly between the genders and goes through the same checks."""
    if not session.get('admin'):
        return "Not authorized", 403
    b = db.session.get(Batch, id)
    if not b:
        return "updated"
    error = apply_batch_update(b, start, end, (cap + 1) // 2, cap // 2)
    if error:
        db.session.rollback()
        return error, 400
    db.session.commit()
    return "updated"


@app.route('/delete_batch/<int:id>')
def delete_batch(id):
    if not session.get('admin'):
        return "Not authorized", 403
    b = Batch.query.get(id)
    if b:
        db.session.delete(b)
        db.session.commit()
    return "deleted"


@app.route('/gallery')
def gallery():
    # No filters to compute or pass anymore — the page just needs the
    # media itself, grouped by category then subcategory. Empty
    # categories are left out entirely so the page never shows an
    # empty "Events & Workshops" section with nothing under it.
    all_media = Gallery.query.filter_by(is_visible=True, is_archived=False) \
                              .order_by(Gallery.id.desc()).all()

    grouped = {}
    for key, info in GALLERY_TAXONOMY.items():
        items = [m for m in all_media if m.category == key]
        if not items:
            continue
        subs = {}
        for m in items:
            subs.setdefault(m.subcategory or "General", []).append(m)
        grouped[key] = {"label": info["label"], "icon": info["icon"], "subs": subs}

    return render_template("gallery.html", grouped=grouped)


@app.route('/student/<int:id>')
def student_detail(id):
    if not session.get('admin'):
        return redirect('/login')
    student = Student.query.get(id)
    batch = Batch.query.get(student.batch_id)
    return render_template('student_detail.html', student=student, batch=batch)


@app.route('/mark_paid/<int:id>')
def mark_paid(id):
    if not session.get('admin'):
        return jsonify({"status": "error", "message": "Please log in again."}), 403
    s = db.session.get(Student, id)
    if s:
        s.payment_status = "Paid"
        db.session.commit()

        threading.Thread(
            target=send_email,
            args=(
                s.email,
                "Application Verified ✅",
                f"""
Dear {s.name},

Greetings from Amrutha Aarogya Kendra Ayurvedic Hospital.

We are pleased to inform you that your application and payment proof have been successfully verified.

Current Status:
--------------------------------------
Payment Status     : Verified ✅
Application Status : Accepted ✅
Internship Status  : Confirmed 🎉
--------------------------------------

You are eligible to attend the Training programme.

Please report to Amrutha Aarogya Kendra Ayurvedic Hospital as per your selected internship schedule and reporting time.
We look forward to welcoming you.

Warm Regards,

Dr.Tukaram Umarani
        (Ayurvedacharya)

Training & Internship Department
Amrutha Aarogya Kendra Ayurvedic Hospital Kalloli
"""
            )
        ).start()

    result = {}
    if s and s.completion_status == "Completed":
        result = maybe_email_certificate(s)      # completed earlier, payment verified just now
    return jsonify({"status": "ok", **result})


@app.route('/mark_completed/<int:id>')
def mark_completed(id):
    if not session.get('admin'):
        return jsonify({"status": "error", "message": "Please log in again."}), 403
    s = db.session.get(Student, id)
    if not s:
        return jsonify({"status": "error", "message": "Student not found"}), 404
    s.completion_status = "Completed"
    if s.application_status != "Approved":
        s.application_status = "Approved"
    db.session.commit()
    # Completing a (paid) student immediately emails them their certificate.
    return jsonify({"status": "ok", **maybe_email_certificate(s)})


@app.route('/delete_student/<int:id>')
def delete_student(id):
    if not session.get('admin'):
        return "Not authorized", 403
    s = db.session.get(Student, id)
    if s:
        threading.Thread(
            target=send_email,
            args=(
                s.email,
                "Internship Application Status",
                f"""
                Dear {s.name},

                Greetings from Amrutha Aarogya Kendra Ayurvedic Hospital.

                Thank you for your interest in our Internship Programme.

                After careful review of your application, we regret to inform you that your application has not been selected for the current internship batch.

                We sincerely appreciate the time and effort you invested in applying. Due to limited internship seats and the selection process, we are unable to offer you a position in this batch.

                We encourage you to apply again for our upcoming internship batches, and we would be pleased to consider your application in the future.

                We wish you every success in your academic and professional journey.

                Warm Regards,

                Dr. Tukaram Umarani
                (Ayurvedacharya)

                Training & Internship Department
                Amrutha Aarogya Kendra Ayurvedic Hospital, Kalloli
                """
            )
        ).start()

        batch = db.session.get(Batch, s.batch_id)
        if batch and batch.filled_slots > 0:
            batch.filled_slots -= 1

        photo, proof = s.photo, s.payment_proof     # read before the row is gone
        db.session.delete(s)
        db.session.commit()
        delete_stored(photo, "photo")
        delete_stored(proof, "proof")

    return "deleted"


@app.route('/fix_batch_counts')
def fix_batch_counts():
    if not session.get('admin'):
        return redirect('/login')
    for batch in Batch.query.all():
        batch.filled_slots = Student.query.filter_by(batch_id=batch.id).count()
    db.session.commit()
    return "Batch counts fixed ✅"


@app.route('/upload_csv', methods=['POST'])
def upload_csv():
    if not session.get('admin'):
        return redirect('/login')
    file = request.files['file']
    reader = csv.reader(file.stream.read().decode("UTF-8").splitlines())
    next(reader)
    for r in reader:
        db.session.add(Student(
            name=r[0], email=r[1], phone=r[2], college=r[3],
            batch_id=int(r[4]), payment_status="Pending"
        ))
    db.session.commit()
    return redirect('/admin')


@app.route('/export_excel')
def export_excel():
    if not session.get('admin'):
        return redirect('/login')
    try:
        data = [{
            "Date": datetime.now().strftime("%Y-%m-%d"),
            "Name": s.name, "Email": s.email, "Phone": s.phone,
            "College": s.college, "Seat": s.seat, "Gender": s.gender,
            "Batch": s.batch_id, "Status": s.application_status
        } for s in Student.query.all()]

        if not data:
            return "No student data available"

        df = pd.DataFrame(data)
        output = io.BytesIO()
        df.to_excel(output, index=False, engine="openpyxl")
        output.seek(0)

        return send_file(
            output, as_attachment=True, download_name="students.xlsx",
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
    except Exception as e:
        return str(e)


# Titles that mean a name already carries its own honorific — "Vaidya." is not added in front of these,
# so a trainee entered as "Dr. Ravi Kumar" never becomes "Vaidya. Dr. Ravi Kumar".
_NAME_TITLES = {"vaidya", "vd", "dr", "prof", "professor", "mr", "mrs", "ms", "miss", "shri", "smt"}


def certificate_prefix(name):
    """'Vaidya.' for every name, unless the name already starts with a title."""
    first = re.split(r"[\s.]+", (name or "").strip().lower(), maxsplit=1)[0]
    return "" if first in _NAME_TITLES else "Vaidya."


def certificate_display_name(name):
    """The name exactly as it should read on a certificate, e-mail or verification page."""
    return f"{certificate_prefix(name)} {(name or '').strip()}".strip()


def public_base_url():
    """The address the QR code should point at. Set PUBLIC_BASE_URL on your
    host to pin it (recommended). Otherwise it's taken from the request,
    upgraded to https on real hosts — behind a proxy Flask often thinks
    it's plain http, and a QR pointing at http:// can fail or warn."""
    pinned = os.getenv("PUBLIC_BASE_URL")
    if pinned:
        return pinned.rstrip("/")
    root = request.url_root.rstrip("/")
    host = request.host.split(":")[0]
    if root.startswith("http://") and host not in ("localhost", "127.0.0.1"):
        root = "https://" + root[len("http://"):]
    return root


def get_or_create_cert_token(student):
    """Each student gets ONE random token, created the first time their
    certificate is generated and then never changed — so a certificate
    printed today still verifies a year from now. The UPDATE only fires
    while the token is still empty, so two simultaneous downloads can't
    each invent a different one and invalidate the first printout."""
    if not student.cert_token:
        Student.query.filter_by(id=student.id, cert_token=None) \
                     .update({"cert_token": secrets.token_urlsafe(9)})
        db.session.commit()
        db.session.refresh(student)
    return student.cert_token


def certificate_is_valid(student):
    """Same three conditions the certificate download itself requires —
    so 'verifies' and 'can be issued' can never disagree."""
    return bool(student
                and student.application_status == "Approved"
                and student.payment_status == "Paid"
                and student.completion_status == "Completed")


@app.route('/verify/<token>')
def verify_certificate(token):
    """Public page opened by scanning the certificate's QR code. Shows only
    what is already printed on the certificate itself — never contact
    details, photo, payment info or anything else from the student record."""
    student = None
    if token and 6 <= len(token) <= 40:
        student = Student.query.filter_by(cert_token=token).first()

    if not certificate_is_valid(student):
        # One generic answer for 'no such token' and 'no longer valid',
        # so the page can't be used to probe which students exist.
        return render_template("verify.html", valid=False), 404

    batch = db.session.get(Batch, student.batch_id) if student.batch_id else None
    start = end = None
    if batch and batch.start_date and batch.end_date:
        try:
            start = datetime.strptime(batch.start_date, "%Y-%m-%d").strftime("%d %b %Y")
            end = datetime.strptime(batch.end_date, "%Y-%m-%d").strftime("%d %b %Y")
        except ValueError:
            start, end = batch.start_date, batch.end_date

    return render_template(
        "verify.html", valid=True,
        name=certificate_display_name(student.name),
        training="Ayurvedic Internship Training",
        start=start, end=end,
        cert_no=f"AAK-{student.id:04d}",
        checked_on=datetime.now().strftime("%d %b %Y"),
    )


def build_certificate_pdf(student, verify_url):
    """The one place a trainee certificate is drawn — used by both the
    download route and the email, so they can never differ."""
    batch = db.session.get(Batch, student.batch_id) if student.batch_id else None

    start_fmt = end_fmt = None
    if batch and batch.start_date and batch.end_date:
        try:
            start_fmt = datetime.strptime(batch.start_date, "%Y-%m-%d").strftime("%d-%b-%Y")
            end_fmt = datetime.strptime(batch.end_date, "%Y-%m-%d").strftime("%d-%b-%Y")
        except ValueError:
            start_fmt = batch.start_date
            end_fmt = batch.end_date

    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    width, height = letter

    draw_certificate(
        c, width, height,
        student_name=student.name,
        name_prefix=certificate_prefix(student.name),
        trainee_photo=load_image_reader(student.photo, "photo"),
        training_type="Ayurveda Training",
        batch_start=start_fmt,
        batch_end=end_fmt,
        cert_no=f"AAK-{student.id:04d}",
        issue_date=datetime.now().strftime("%d-%b-%Y"),
        verify_url=verify_url,
        logo_path="static/logo.jpg",
        seal_path="static/seal.png",
    )
    c.showPage()
    c.save()
    return buffer.getvalue()


def _certificate_filename(name):
    safe = re.sub(r"[^A-Za-z0-9 _.-]+", "", name or "Trainee").strip() or "Trainee"
    return f"Amruta Arogya Kendra Training Certificate - {safe}.pdf"


def _deliver_certificate(student_id, to_email, name, pdf_bytes, filename, verify_url):
    """Runs in a background thread so completing a student never waits on
    the mail server. Only records 'emailed' if the send actually succeeded,
    so a failure leaves the admin able to resend."""
    first_name = (name or "Trainee").split()[0]
    html = f"""
    <html><body style="font-family:Arial,sans-serif;background:#f4f8f4;padding:20px;">
    <div style="max-width:620px;margin:auto;background:#fff;padding:30px;border-radius:15px;border:1px solid #ddd;">
      <h2 style="text-align:center;color:#0f3a29;margin:0 0 4px;">🌿 Amrutha Aarogya Kendra</h2>
      <h3 style="text-align:center;color:#cf9f45;margin:0 0 22px;">Congratulations! Your Certificate</h3>
      <p>Dear <b>{certificate_display_name(name)}</b>,</p>
      <p>Congratulations on successfully completing your Ayurvedic internship training with us.
         Your certificate is attached to this email as a PDF.</p>
      <div style="background:#e6f7ec;padding:14px;border-radius:10px;text-align:center;margin:18px 0;">
        <div style="font-size:12px;color:#516557;">Certificate No.</div>
        <div style="font-size:20px;font-weight:bold;color:#0f3a29;">AAK-{student_id:04d}</div>
      </div>
      <p style="font-size:13px;color:#516557;">Anyone can confirm your certificate is genuine by scanning the QR code
         printed on it, or by opening
         <a href="{verify_url}" style="color:#0f3a29;">this verification link</a>.</p>
      <p>We wish you every success ahead, {first_name}.</p>
      <p style="margin-top:22px;">Warm Regards,<br><b>Dr. Tukaram Umarani</b><br>Ayurvedacharya<br>
         Amrutha Aarogya Kendra Ayurvedic Hospital, Kalloli</p>
      <hr style="border:none;border-top:1px solid #eee;margin:20px 0;">
      <p style="font-size:12px;color:#888;">📞 +91 97421 51414 &nbsp;·&nbsp; WhatsApp +91 99168 03734</p>
    </div></body></html>
    """
    ok = send_email(to_email, "🎓 Your Internship Certificate — Amrutha Aarogya Kendra", html,
                    attachments=[(filename, pdf_bytes)])
    if ok:
        with app.app_context():
            Student.query.filter_by(id=student_id).update({"cert_emailed_at": datetime.utcnow()})
            db.session.commit()


def maybe_email_certificate(student, force=False):
    """Email the certificate PDF to the trainee. Returns a small dict the
    admin UI turns into a message. Never raises — emailing is a bonus, and
    must not be able to break marking someone complete."""
    try:
        if not certificate_is_valid(student):
            return {"emailed": False, "reason": "Certificate isn't ready yet (payment must be verified and training completed)."}
        if not student.email:
            return {"emailed": False, "reason": "No email address on file for this student."}
        if student.cert_emailed_at and not force:
            return {"emailed": False, "already": True, "reason": "Certificate was already emailed."}

        verify_url = f"{public_base_url()}/verify/{get_or_create_cert_token(student)}"
        pdf = build_certificate_pdf(student, verify_url)
        threading.Thread(
            target=_deliver_certificate,
            args=(student.id, student.email, student.name, pdf, _certificate_filename(student.name), verify_url),
        ).start()
        return {"emailed": True, "to": student.email}
    except Exception as e:
        print("Certificate email setup failed:", e)
        return {"emailed": False, "reason": "Couldn't prepare the email — the certificate can still be downloaded."}


@app.route('/certificate/<int:id>')
def certificate(id):
    s = db.session.get(Student, id)
    if s is None:
        return "Student not found", 404
    if s.application_status != "Approved":
        return "Certificate available only for approved trainees"
    if s.payment_status != "Paid":
        return "Payment not completed"
    if s.completion_status != "Completed":
        return "Training not completed"

    verify_url = f"{public_base_url()}/verify/{get_or_create_cert_token(s)}"
    pdf = build_certificate_pdf(s, verify_url)

    return send_file(
        io.BytesIO(pdf), as_attachment=True,
        download_name=_certificate_filename(s.name),
        mimetype="application/pdf",
    )


@app.route('/admin/email_certificate/<int:id>')
def admin_email_certificate(id):
    """The 'Email certificate' button in the student drawer — also used to
    resend. force=True so it works even if one was already sent."""
    if not session.get('admin'):
        return jsonify({"status": "error", "message": "Not authorized"}), 403
    s = db.session.get(Student, id)
    if s is None:
        return jsonify({"status": "error", "message": "Student not found"}), 404
    return jsonify({"status": "ok", **maybe_email_certificate(s, force=True)})


@app.route('/certificate/blank')
def certificate_blank():
    if not session.get('admin'):
        return redirect('/login')

    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    width, height = letter

    draw_certificate(
        c, width, height,
        student_name="_______________________",
        name_prefix="Vaidya.",
        training_type="Panchakarma and Viddh-Agnikarma",
        batch_start="__________",
        batch_end="__________",
        logo_path="static/logo.jpg",
        seal_path="static/seal.png",
    )
    c.showPage()
    c.save()
    buffer.seek(0)

    return send_file(
        buffer, as_attachment=True,
        download_name="Amruta_Arogya_Kendra_Blank_Certificate_Template.pdf",
        mimetype="application/pdf",
    )


@app.route('/admin/quick_certificate', methods=['POST'])
def quick_certificate():
    if not session.get('admin'):
        return redirect('/login')

    name = request.form.get('name', '').strip()
    if not name:
        return "Name is required"

    training_type = request.form.get('training_type') or "Panchakarma and Viddh-Agnikarma"
    batch_start = request.form.get('batch_start') or "N/A"
    batch_end = request.form.get('batch_end') or "N/A"

    # Optional photo. Checked like every other upload, drawn straight into the PDF from memory and then
    # forgotten: nothing is written to disk or Cloudinary, because there is no student record to attach it to.
    photo_reader = None
    photo_file = request.files.get('photo')
    if photo_file and photo_file.filename:
        error = validate_upload(photo_file, ALLOWED_IMAGE_EXT, "Photo", "a JPG, PNG or WEBP image", verify_image=True)
        if error:
            return f"❌ {error}", 400
        try:
            photo_reader = ImageReader(io.BytesIO(photo_file.read()))
        except Exception:
            return "❌ That photo couldn't be read.", 400

    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    width, height = letter

    draw_certificate(
        c, width, height,
        student_name=name,
        name_prefix=certificate_prefix(name),
        trainee_photo=photo_reader,
        training_type=training_type,
        batch_start=batch_start,
        batch_end=batch_end,
        logo_path="static/logo.jpg",
        seal_path="static/seal.png",
    )
    c.showPage()
    c.save()
    buffer.seek(0)

    return send_file(
        buffer, as_attachment=True,
        download_name=f"Amruta Arogya Kendra Training Certificate - {name}.pdf",
        mimetype="application/pdf",
    )


# ---------------- CLOUDINARY ADMIN TOOLS ----------------
@app.route('/admin/cloudinary_check')
def cloudinary_check():
    """One-click proof that Cloudinary is wired up correctly on THIS server:
    uploads a 1-pixel private test image, opens it through a signed link,
    then deletes it. Visit /admin/cloudinary_check while logged in."""
    if not session.get('admin'):
        return redirect('/login')

    if cloudinary is None:
        return jsonify({"ok": False, "problem": "The 'cloudinary' package isn't installed. Add `cloudinary` to requirements.txt and redeploy."}), 500
    if not os.getenv("CLOUDINARY_URL"):
        return jsonify({"ok": False, "problem": "CLOUDINARY_URL isn't set. Add it in your host's environment variables (format: cloudinary://API_KEY:API_SECRET@CLOUD_NAME) and redeploy."}), 500

    import base64
    tiny_png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")
    steps = []
    public_id = None
    try:
        res = cloudinary.uploader.upload(io.BytesIO(tiny_png), folder="aak/_healthcheck", resource_type="image",
                                         type="authenticated", unique_filename=True)
        public_id = res["public_id"]
        steps.append("Upload (private): OK")

        with urllib.request.urlopen(media_url(PRIVATE_PREFIX + public_id), timeout=10) as r:
            steps.append(f"Signed link opens: OK (HTTP {r.status})")

        try:
            urllib.request.urlopen(f"https://res.cloudinary.com/{cloudinary.config().cloud_name}/image/authenticated/v1/{public_id}", timeout=10)
            steps.append("WARNING: the private file was reachable WITHOUT a signature")
        except Exception:
            steps.append("Unsigned link is refused: OK (files are really private)")

        cloudinary.uploader.destroy(public_id, type="authenticated", resource_type="image")
        steps.append("Delete: OK")
        return jsonify({"ok": True, "steps": steps})
    except Exception as e:
        if public_id:
            try:
                cloudinary.uploader.destroy(public_id, type="authenticated", resource_type="image")
            except Exception:
                pass
        return jsonify({"ok": False, "steps": steps, "problem": str(e)}), 500


@app.route('/admin/migrate_to_cloudinary')
def migrate_to_cloudinary():
    """Moves files that already exist on this server's disk (old payment
    proofs, student photos, gallery images) into Cloudinary and updates the
    database to point at them. Safe to run repeatedly — it skips anything
    already moved, and it keeps the local copy. Does at most 25 files per
    visit so a slow connection can't time out; just refresh until
    'remaining' reaches 0."""
    if not session.get('admin'):
        return redirect('/login')
    if not cloud_enabled():
        return jsonify({"status": "error", "message": "Cloudinary isn't switched on (CLOUDINARY_URL not set, or the 'cloudinary' package isn't installed). Run /admin/cloudinary_check first."}), 400

    LIMIT = 25
    report = {"uploaded": 0, "already_in_cloud": 0, "missing_on_disk": [], "failed": []}
    budget = [LIMIT]

    def in_cloud(v):
        return v.startswith(PRIVATE_PREFIX) or v.startswith("http")

    def upload_local(value, kind, resource_type, private, folder):
        path = f"static/{LOCAL_DIRS[kind]}{value}"
        if not os.path.exists(path):
            report["missing_on_disk"].append(value)
            return None
        if private:
            res = cloudinary.uploader.upload(path, folder=f"aak/{folder}", resource_type="image",
                                             type="authenticated", unique_filename=True)
            return PRIVATE_PREFIX + res["public_id"]
        res = cloudinary.uploader.upload(path, folder="aak/gallery", resource_type=resource_type,
                                         type="upload", unique_filename=True)
        return res["secure_url"]

    pending_students = Student.query.all()
    for st in pending_students:
        for attr, kind, folder in (("photo", "photo", "student_photos"), ("payment_proof", "proof", "payment_proofs")):
            v = getattr(st, attr)
            if not v:
                continue
            if in_cloud(v):
                report["already_in_cloud"] += 1
                continue
            if budget[0] <= 0:
                continue
            try:
                new = upload_local(v, kind, "image", True, folder)
                if new:
                    setattr(st, attr, new)
                    db.session.commit()
                    report["uploaded"] += 1
                    budget[0] -= 1
            except Exception as e:
                db.session.rollback()
                report["failed"].append(f"{attr} of student {st.id}: {e}")

    for g in Gallery.query.all():
        v = g.image
        if not v or g.media_type == "youtube":
            continue
        if in_cloud(v):
            report["already_in_cloud"] += 1
            continue
        if budget[0] <= 0:
            continue
        try:
            rtype = "video" if g.media_type == "video" else "image"
            new = upload_local(v, "gallery", rtype, False, "gallery")
            if new:
                g.image = new
                g.thumbnail = video_thumb_from_url(new) if rtype == "video" else g.thumbnail
                db.session.commit()
                report["uploaded"] += 1
                budget[0] -= 1
        except Exception as e:
            db.session.rollback()
            report["failed"].append(f"gallery item {g.id}: {e}")

    # How many local files are still waiting to be moved?
    remaining = 0
    for st in Student.query.all():
        for attr, kind in (("photo", "photo"), ("payment_proof", "proof")):
            v = getattr(st, attr)
            if v and not in_cloud(v) and os.path.exists(f"static/{LOCAL_DIRS[kind]}{v}"):
                remaining += 1
    for g in Gallery.query.all():
        if g.image and g.media_type != "youtube" and not in_cloud(g.image) \
                and os.path.exists(f"static/gallery/{g.image}"):
            remaining += 1

    report["remaining"] = remaining
    report["status"] = "done" if remaining == 0 else "more_to_do — refresh this page to continue"
    return jsonify(report)


@app.route('/receipt/<int:id>')
def receipt(id):
    student = Student.query.get(id)
    return render_template("receipt.html", student=student)


@app.route('/')
def home():
    # Persistent counter — survives restarts/redeploys, unlike the old
    # `visits = 0` global Python variable which reset to zero every
    # time the app process restarted (which happens on every deploy,
    # and on many hosts also on idle-sleep/scale events).
    stat = SiteStat.query.filter_by(key='visits').first()
    if not stat:
        # First time this new persistent counter is ever created — seed
        # it with your current count instead of starting over at zero.
        # Set INITIAL_VISIT_COUNT to whatever number your site shows
        # right now, deploy once, then you can remove the env var —
        # it's only read on this one-time creation of the row.
        starting_value = int(os.getenv("INITIAL_VISIT_COUNT", "0"))
        stat = SiteStat(key='visits', value=starting_value)
        db.session.add(stat)
    stat.value += 1
    db.session.commit()
    visits = stat.value

    featured_media = Gallery.query.filter_by(featured=True, is_visible=True, is_archived=False) \
                                   .order_by(Gallery.display_order).limit(6).all()
    if not featured_media:
        featured_media = Gallery.query.filter_by(is_visible=True, is_archived=False) \
                                       .order_by(Gallery.id.desc()).limit(6).all()

    return render_template("index.html", visits=visits, featured_media=featured_media)


def create_initial_batches():
    year = datetime.now().year
    for month in range(1, 13):
        last_day = calendar.monthrange(year, month)[1]
        start1 = f"{year}-{month:02d}-01"
        end1 = f"{year}-{month:02d}-{last_day}"
        if not Batch.query.filter_by(start_date=start1).first():
            db.session.add(Batch(start_date=start1, end_date=end1, capacity=SEATS_PER_GENDER * 2, male_capacity=SEATS_PER_GENDER, female_capacity=SEATS_PER_GENDER, filled_slots=0))

        if month == 12:
            next_month, next_year = 1, year + 1
        else:
            next_month, next_year = month + 1, year

        start2 = f"{year}-{month:02d}-15"
        end2 = f"{next_year}-{next_month:02d}-14"
        if not Batch.query.filter_by(start_date=start2).first():
            db.session.add(Batch(start_date=start2, end_date=end2, capacity=SEATS_PER_GENDER * 2, male_capacity=SEATS_PER_GENDER, female_capacity=SEATS_PER_GENDER, filled_slots=0))

    db.session.commit()


def prepare_batches():
    batches = Batch.query.order_by(Batch.start_date).all()
    result = []
    today = datetime.today()
    current_month = datetime(today.year, today.month, 1)

    if today.month == 12:
        limit_month = datetime(today.year + 1, 2, 1)
    elif today.month == 11:
        limit_month = datetime(today.year + 1, 1, 1)
    else:
        limit_month = datetime(today.year, today.month + 2, 1)

    for b in batches:
        try:
            start = datetime.strptime(b.start_date, "%Y-%m-%d")
            end = datetime.strptime(b.end_date, "%Y-%m-%d")
        except Exception:
            continue

        if hasattr(b, "is_active") and not b.is_active:
            continue
        if start < current_month:
            continue
        if start >= limit_month:
            continue

        info = batch_seat_summary(b)

        result.append({
            "id": b.id,
            "label": f"{start.strftime('%d %b')} → {end.strftime('%d %b')}",
            "male_left": info["male_left"],
            "female_left": info["female_left"]
        })

    return result


@app.route('/auto_batches')
def auto_batches():
    # Referenced by the "Auto Generate" button in Admin -> Quick Actions,
    # which had no matching route at all (a dead link, 404 on click).
    # Reuses the same batch-generation logic already run at startup.
    if not session.get('admin'):
        return redirect('/login')
    create_initial_batches()
    return redirect('/admin')


@app.route('/toggle_batch/<int:id>')
def toggle_batch(id):
    if not session.get('admin'):
        return redirect('/login')
    batch = Batch.query.get_or_404(id)
    batch.is_active = not batch.is_active
    db.session.commit()
    return redirect('/admin')


def ensure_gallery_columns():
    inspector = inspect(db.engine)
    existing_cols = {c['name'] for c in inspector.get_columns('gallery')}
    new_cols = {
        'media_type':    "VARCHAR(10) DEFAULT 'photo'",
        'description':   "TEXT",
        'subcategory':   "VARCHAR(100)",
        'category_id':   "INTEGER",
        'batch_id':      "INTEGER",
        'event_id':      "INTEGER",
        'external_url':  "VARCHAR(500)",
        'thumbnail':     "VARCHAR(255)",
        'featured':      "BOOLEAN DEFAULT 0",
        'is_visible':    "BOOLEAN DEFAULT 1",
        'display_order': "INTEGER DEFAULT 0",
        'is_archived':   "BOOLEAN DEFAULT 0",
    }
    with db.engine.connect() as conn:
        for col, coltype in new_cols.items():
            if col not in existing_cols:
                conn.execute(text(f"ALTER TABLE gallery ADD COLUMN {col} {coltype}"))
        conn.commit()


def ensure_batch_columns():
    """Adds male_capacity / female_capacity to an existing `batch` table.
    Existing batches are given the seats they ALREADY had in practice
    (3 male + 3 female, because the old code ignored the single capacity
    number) and their total `capacity` is brought in line, so nothing changes
    for current students until an admin edits a batch."""
    inspector = inspect(db.engine)
    existing = {c['name'] for c in inspector.get_columns('batch')}
    with db.engine.connect() as conn:
        for col in ('male_capacity', 'female_capacity'):
            if col not in existing:
                conn.execute(text(f"ALTER TABLE batch ADD COLUMN {col} INTEGER"))
        conn.execute(text(
            "UPDATE batch SET male_capacity = :g, female_capacity = :g, capacity = :t "
            "WHERE male_capacity IS NULL OR female_capacity IS NULL"
        ), {"g": SEATS_PER_GENDER, "t": SEATS_PER_GENDER * 2})
        # The total is always male + female. Older rows can disagree (e.g. a leftover
        # single capacity of 30 next to 3 + 3 seats) — bring them in line.
        conn.execute(text(
            "UPDATE batch SET capacity = male_capacity + female_capacity "
            "WHERE capacity IS NULL OR capacity <> male_capacity + female_capacity"
        ))
        conn.commit()


def ensure_student_columns():
    """Same reasoning as ensure_gallery_columns — the `dob` column is new
    on an existing `student` table, so it needs an explicit ALTER TABLE
    rather than relying on db.create_all()."""
    inspector = inspect(db.engine)
    existing_cols = {c['name'] for c in inspector.get_columns('student')}
    with db.engine.connect() as conn:
        if 'dob' not in existing_cols:
            conn.execute(text("ALTER TABLE student ADD COLUMN dob VARCHAR(20)"))
        if 'created_at' not in existing_cols:
            conn.execute(text("ALTER TABLE student ADD COLUMN created_at TIMESTAMP"))
        if 'cert_token' not in existing_cols:
            conn.execute(text("ALTER TABLE student ADD COLUMN cert_token VARCHAR(40)"))
        if 'cert_emailed_at' not in existing_cols:
            conn.execute(text("ALTER TABLE student ADD COLUMN cert_emailed_at TIMESTAMP"))
        conn.commit()


def ensure_gallery_category_remap():
    """The original hardcoded categories used the key 'interns'; the new
    fixed taxonomy (GALLERY_TAXONOMY) calls the same thing 'internship'.
    Without this, any photo uploaded under the old key would silently
    stop appearing anywhere in the redesigned gallery. Safe to run every
    startup — it only touches rows that still have the old key.
    """
    Gallery.query.filter_by(category="interns").update({Gallery.category: "internship"})

    # Photos uploaded through the PREVIOUS Media Library version (before
    # the taxonomy redesign) stored a category_id (foreign key to the
    # now-retired Category table) instead of the plain `category` string
    # this version actually reads — meaning every one of those existing
    # photos would silently vanish from the gallery, with no error and
    # no indication why. This recovers the ones that map cleanly onto
    # the new 5 fixed categories (the ones this app auto-created by
    # default); anything with a custom category name someone typed in
    # by hand can't be guessed automatically and is left for the admin
    # to fix with the "🏷️ Set Category" button on that card instead —
    # visible and fixable, rather than silently dropped.
    name_to_key = {
        "hospital infrastructure": "hospital",
        "clinical training": "doctors",
        "student life": "internship",
        "events": "events",
        "panchakarma": "panchakarma",
    }
    orphaned = Gallery.query.filter(
        Gallery.category.is_(None),
        Gallery.category_id.isnot(None)
    ).all()
    for row in orphaned:
        cat = db.session.get(Category, row.category_id)
        if cat and cat.name.strip().lower() in name_to_key:
            row.category = name_to_key[cat.name.strip().lower()]

    db.session.commit()


if app.secret_key == "fallback123":
    print("⚠️  SECURITY: SECRET_KEY is not set — sessions are signed with a publicly known default. Set SECRET_KEY on your host.")
if not os.getenv("ADMIN_PASS_HASH") and not os.getenv("ADMIN_PASS"):
    print("⚠️  SECURITY: still using the built-in admin password from the source code. Set ADMIN_PASS_HASH (see the note above the login code).")


with app.app_context():
    db.create_all()
    ensure_gallery_columns()
    ensure_gallery_category_remap()
    ensure_student_columns()
    ensure_batch_columns()

    # Standard batches are created for a year only if that year has none yet. (Calling
    # create_initial_batches() on every start brings back any batch an admin deleted.)
    if not Batch.query.filter(Batch.start_date.like(f"{datetime.now().year}-%")).first():
        create_initial_batches()


import resend
resend.api_key = os.getenv("RESEND_API_KEY")


def send_email(to_email, subject, message, attachments=None):
    """Send via Resend. Returns True/False so callers can react to a failure.

    IMPORTANT — set MAIL_FROM on your host to an address on a domain you've
    verified in Resend (e.g. "Amrutha Aarogya Kendra <noreply@yourdomain.in>").
    The default onboarding@resend.dev is Resend's TEST sender: it only
    delivers to the email address of your own Resend account, so students
    would never actually receive anything."""
    if not to_email:
        return False

    body = message
    if "<" not in body:                       # plain-text messages: keep their line breaks
        body = body.replace("\n", "<br>")

    payload = {
        "from": os.getenv("MAIL_FROM", "onboarding@resend.dev"),
        "to": [to_email],
        "subject": subject,
        "html": body,
    }
    if attachments:
        payload["attachments"] = [{"filename": name, "content": list(data)} for name, data in attachments]

    try:
        resend.Emails.send(payload)
        print("✅ Email sent successfully")
        return True
    except Exception as e:
        print("❌ Email failed:", e)
        return False


# -------------------- CERTIFICATE GENERATOR --------------------
NAVY = (0.086, 0.196, 0.337)
NAVY_DARK = (0.05, 0.13, 0.24)
GOLD = (0.420, 0.243, 0.149)
INK = (0.09, 0.13, 0.18)
CREAM = (0.996, 0.992, 0.973)


def _fit_font(c, text, font, max_w, start, min_size=13):
    size = start
    while size > min_size and c.stringWidth(text, font, size) > max_w:
        size -= 1
    return size


def _draw_spaced_centered(c, text, font, size, cx, y, tracking, color):
    c.setFont(font, size)
    widths = [c.stringWidth(ch, font, size) for ch in text]
    total = sum(widths) + tracking * (len(text) - 1)
    x = cx - total / 2
    c.setFillColorRGB(*color)
    for ch, w in zip(text, widths):
        c.drawString(x, y, ch)
        x += w + tracking


def _wrap_text(c, text, font, size, max_width):
    """Greedy word-wrap to a fixed pixel width. This is what actually
    fixes the ragged-looking certificate paragraph: instead of manually
    hardcoded line breaks (which have no relationship to how wide each
    line actually renders, and get worse the longer training_type or
    the dates are), this fills every line as close to max_width as
    possible, so the centered block reads as one clean rectangle
    instead of a jagged staircase of very different line lengths."""
    words = text.split()
    lines = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if c.stringWidth(candidate, font, size) <= max_width:
            current = candidate
        else:
            if current:
                lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def draw_certificate(
    c, width, height, *,
    student_name, trainee_photo=None, training_type, batch_start, batch_end,
    doctor_name="Dr. Tukaram B Umarani", doctor_cred="MS (Ayu)",
    hospital_line1="AMRUTA AAROGYA KENDRA,",
    hospital_line2="SPECIALITY AYURVEDA HOSPITAL, KALLOLI",
    address_lines=None, name_prefix="", cert_no=None, issue_date=None, verify_url=None,
    logo_path="static/logo.jpg", seal_path="static/seal.png",
):
    if address_lines is None:
        address_lines = [
            "Amruta Aarogya Kendra,",
            "Speciality Ayurveda Hospital",
            "Kalloli-591224 Tq: Mudalagi",
            "Dist: Belagavi Mob: 9742151414",
        ]

    c.setFillColorRGB(*CREAM)
    c.rect(0, 0, width, height, stroke=0, fill=1)

    outer = 18
    inner = 27

    wave_h = 42
    c.saveState()
    p = c.beginPath()
    p.moveTo(0, 0)
    p.lineTo(0, wave_h * 0.5)
    p.curveTo(width * 0.16, wave_h * 1.35, width * 0.34, wave_h * 1.35, width * 0.5, wave_h * 0.55)
    p.curveTo(width * 0.66, wave_h * -0.2, width * 0.84, wave_h * -0.2, width, wave_h * 0.55)
    p.lineTo(width, 0)
    p.close()
    c.setFillColorRGB(*NAVY)
    c.drawPath(p, stroke=0, fill=1)
    c.restoreState()

    c.saveState()
    c.setStrokeColorRGB(*GOLD)
    c.setLineWidth(1.4)
    p2 = c.beginPath()
    p2.moveTo(0, wave_h * 0.5 + 7)
    p2.curveTo(width * 0.16, wave_h * 1.35 + 7, width * 0.34, wave_h * 1.35 + 7, width * 0.5, wave_h * 0.55 + 7)
    p2.curveTo(width * 0.66, wave_h * -0.2 + 7, width * 0.84, wave_h * -0.2 + 7, width, wave_h * 0.55 + 7)
    c.drawPath(p2, stroke=1, fill=0)
    c.restoreState()

    c.setStrokeColorRGB(*GOLD)
    c.setLineWidth(1.2)
    c.rect(outer, outer, width - 2 * outer, height - 2 * outer, stroke=1, fill=0)

    c.setStrokeColorRGB(*NAVY)
    c.setLineWidth(1.8)
    c.rect(inner, inner, width - 2 * inner, height - 2 * inner, stroke=1, fill=0)

    bar_w = 20

    c.saveState()
    top_bar_h = 148
    p3 = c.beginPath()
    p3.moveTo(outer, height - outer)
    p3.lineTo(outer + bar_w, height - outer)
    p3.lineTo(outer + bar_w, height - outer - top_bar_h + 34)
    p3.lineTo(outer, height - outer - top_bar_h)
    p3.close()
    c.setFillColorRGB(*NAVY)
    c.drawPath(p3, stroke=0, fill=1)
    c.setStrokeColorRGB(*GOLD)
    c.setLineWidth(2)
    c.line(outer - 1, height - outer - top_bar_h + 16, outer + bar_w + 1, height - outer - top_bar_h + 50)
    c.restoreState()

    c.saveState()
    bot_bar_h = 128
    base_y = outer + wave_h * 0.5
    p4 = c.beginPath()
    p4.moveTo(outer, base_y)
    p4.lineTo(outer + bar_w, base_y)
    p4.lineTo(outer + bar_w, base_y + bot_bar_h - 30)
    p4.lineTo(outer, base_y + bot_bar_h)
    p4.close()
    c.setFillColorRGB(*NAVY)
    c.drawPath(p4, stroke=0, fill=1)
    c.setStrokeColorRGB(*GOLD)
    c.setLineWidth(2)
    c.line(outer - 1, base_y + bot_bar_h - 46, outer + bar_w + 1, base_y + bot_bar_h - 10)
    c.restoreState()

    cx = width / 2

    seal_r = 46
    seal_cy = height - 100
    if logo_path:
        try:
            img = ImageReader(logo_path)
            c.drawImage(img, cx - seal_r, seal_cy - seal_r, width=seal_r * 2, height=seal_r * 2,
                        preserveAspectRatio=True, mask='auto')
        except Exception:
            pass

    c.setFillColorRGB(*GOLD)
    c.setFont("Times-Bold", 17)
    c.drawCentredString(cx, height - 170, hospital_line1)
    c.setFont("Times-Bold", 11.5)
    c.drawCentredString(cx, height - 187, hospital_line2)

    _draw_spaced_centered(c, "CERTIFICATE", "Times-Bold", 42, cx, height - 246, 4.5, NAVY)
    _draw_spaced_centered(c, f"OF {training_type.upper()}", "Helvetica-Bold", 11.5, cx, height - 272, 2.2,GOLD)

    c.setFillColorRGB(*INK)
    c.setFont("Times-Italic", 15)
    c.drawCentredString(cx, height - 306, "This is to certify that")

    name_text = f"{name_prefix} {student_name}".strip()
    name_font = "Times-Bold"
    name_size = _fit_font(c, name_text, name_font, width - 2 * inner - 100, 24)
    c.setFillColorRGB(*NAVY_DARK)
    c.setFont(name_font, name_size)
    c.drawCentredString(cx, height - 340, name_text)

    nw = c.stringWidth(name_text, name_font, name_size)
    c.setStrokeColorRGB(*NAVY)
    c.setLineWidth(0.8)
    c.line(cx - nw / 2 - 24, height - 350, cx + nw / 2 + 24, height - 350)
    body_text = (
        f"has successfully completed a hands-on training programme in "
        f"{training_type} under the expert guidance of {doctor_name}, "
        f"{doctor_cred}, at {hospital_line1.rstrip(',').title()}, "
        f"{hospital_line2.title()}, during the period from "
        f"{batch_start} to {batch_end}. "
        f"The training provided in-depth exposure to classical Ayurveda "
        f"procedures and patient care, enhancing practical knowledge "
        f"and clinical skills."
        )
        # Certificate paragraph - justified alignment
    c.setFillColorRGB(*INK)

    body_font = "Helvetica"
    body_size = 13.5
    leading = 21

    body_max_width = width - 2 * inner - 100

    body_lines = _wrap_text(
        c, body_text, body_font, body_size, body_max_width
    )

    y = height - 375

    for i, line in enumerate(body_lines):
        c.setFont(body_font, body_size)

        # Justify all lines except the last
        if i < len(body_lines) - 1 and " " in line:
            words = line.split()
            text_width = sum(
                c.stringWidth(word, body_font, body_size)
                for word in words
            )

            space_width = (
                body_max_width - text_width
            ) / (len(words) - 1)

            x = cx - body_max_width / 2

            for word in words:
                c.drawString(x, y, word)
                x += c.stringWidth(word, body_font, body_size) + space_width

        else:
            c.drawCentredString(cx, y, line)

        y -= leading

    # =========================================================
    # FOOTER — two balanced columns instead of everything stacked left.
    # LEFT  = identity of who's being certified (photo + straddling seal)
    # RIGHT = identity of who's certifying them (signature + credentials)
    # This is the standard diploma convention, and it's what actually
    # balances the page — both sides now carry comparable visual weight.
    #
    # Vertical zones (measured, not guessed) so nothing here can ever
    # collide with the decorative wave again: the wave's true peak was
    # numerically verified at y≈48. Everything below y=90 is off-limits
    # to any footer content; the disclaimer strip (y=50-78) is reserved
    # and untouchable by anything added above it in the future.
    # =========================================================
    footer_top = 210      # top of the photo/signature row
    footer_bottom = 95    # bottom of the photo/signature row (>90 clearance kept)

    cx_left = inner + 20 + 45     # rough visual center of the left column
    cx_right = width - inner - 20 - 85   # rough visual center of the right column

    # ---- LEFT: trainee photo with the hospital seal straddling its edge ----
    photo_w, photo_h = 90, 110
    photo_x = inner + 20
    photo_y = footer_bottom + 5

    if trainee_photo:
        # trainee_photo is an ImageReader (already loaded by the caller from
        # wherever the file lives) — this function no longer needs to know.
        try:
            c.drawImage(trainee_photo, photo_x, photo_y, width=photo_w, height=photo_h,
                        preserveAspectRatio=True, mask='auto')
        except Exception as e:
            print("Photo Error:", e)

        try:
            seal = ImageReader(seal_path)
            c.drawImage(seal, photo_x + photo_w - 32, photo_y - 8, width=64, height=64, mask='auto')
        except Exception as e:
            print("Seal Error:", e)
    else:
        # No trainee photo on file (blank template / quick certificate) —
        # show the seal alone, centered in the same column, instead of
        # leaving an empty gap or a seal awkwardly straddling nothing.
        try:
            seal = ImageReader(seal_path)
            seal_size = 72
            c.drawImage(seal, cx_left - seal_size / 2, photo_y + (photo_h - seal_size) / 2,
                        width=seal_size, height=seal_size, mask='auto')
        except Exception as e:
            print("Seal Error:", e)

    # ---- RIGHT: signature line + doctor's credentials, centered ----
    sig_x1 = width - inner - 190
    sig_x2 = width - inner - 20
    sig_cx = (sig_x1 + sig_x2) / 2
    sig_y = footer_top - 10

    c.setStrokeColorRGB(*INK)
    c.setLineWidth(0.7)
    c.line(sig_x1, sig_y, sig_x2, sig_y)

    c.setFillColorRGB(*NAVY_DARK)
    c.setFont("Helvetica-Bold", 10.5)
    c.drawCentredString(sig_cx, sig_y - 15, doctor_name)
    c.setFont("Helvetica-Oblique", 8.5)
    c.drawCentredString(sig_cx, sig_y - 27, doctor_cred)
    c.setFont("Helvetica", 8)
    for i, line in enumerate(address_lines):
        c.drawCentredString(sig_cx, sig_y - 40 - i * 11, line)

    # ---- Verification QR: centered between photo/seal (left) and signature
    # (right). Only drawn when there's a real record to verify against —
    # the blank template and quick certificates have none, so they get no
    # QR rather than a QR that leads nowhere.
    if verify_url:
        qr_size = 80
        box_w, box_h = qr_size + 14, qr_size + 26
        box_x = cx - box_w / 2
        box_y = 86
        c.saveState()
        c.setFillColorRGB(1, 1, 1)
        c.setStrokeColorRGB(*GOLD)
        c.setLineWidth(1)
        c.roundRect(box_x, box_y, box_w, box_h, 8, stroke=1, fill=1)
        c.restoreState()

        widget = QrCodeWidget(verify_url, barLevel="M")
        widget.barFillColor = colors.Color(*NAVY_DARK)
        x0, y0, x1, y1 = widget.getBounds()
        drawing = Drawing(qr_size, qr_size,
                          transform=[qr_size / (x1 - x0), 0, 0, qr_size / (y1 - y0), 0, 0])
        drawing.add(widget)
        renderPDF.draw(drawing, c, cx - qr_size / 2, box_y + 18)

        c.setFillColorRGB(*NAVY_DARK)
        c.setFont("Helvetica-Bold", 7.5)
        c.drawCentredString(cx, box_y + 7, "SCAN TO VERIFY")

    # ---- Reserved disclaimer strip — permanently clear of the wave ----
    if cert_no:
        c.setFillColorRGB(0.5, 0.5, 0.5)
        c.setFont("Helvetica", 7.5)
        c.drawString(inner + 14, 78, f"Cert. No: {cert_no}")

    c.setStrokeColorRGB(*GOLD)
    c.setLineWidth(0.7)
    c.line(inner + 20, 68, width - inner - 20, 68)
    c.setFillColorRGB(*NAVY_DARK)
    c.setFont("Helvetica-Oblique", 8.5)
    c.drawCentredString(cx, 56,
                         "This certificate is system-generated by Amrutha Aarogya Kendra Ayurvedic Hospital.")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))
