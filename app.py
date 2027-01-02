"""Librarium – a local Flask app for tracking reading statistics.

User databases and full-size images live in the platform application data
directory, while thumbnails remain in SQLite.
"""

import hashlib
import io
import json
import math
import os
import re
import sys
import shutil
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
import uuid as uuid_module
from collections import Counter
from datetime import datetime, date, timedelta
from html.parser import HTMLParser
from pathlib import Path

import markdown as _markdown_lib
from PIL import Image
from pillow_heif import register_heif_opener

register_heif_opener()          # adds AVIF / HEIF support to Pillow

from flask import (
    Flask,
    Response,
    abort,
    flash,
    g,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

# ── Paths ────────────────────────────────────────────────────────────────
SOURCE_DIR = Path(__file__).resolve().parent
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", SOURCE_DIR))
APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else SOURCE_DIR
BASE_DIR = BUNDLE_DIR


def _get_data_dir() -> Path:
    """Return the platform-appropriate application data directory.

    Windows:  %APPDATA%/Librarium
    macOS:    ~/Library/Application Support/Librarium
    Linux:    ~/.local/share/Librarium  (XDG_DATA_HOME fallback)
    """
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "Librarium"


DATA_DIR = _get_data_dir()
BACKUP_DIR = DATA_DIR / "backups"
USERS_FILE = DATA_DIR / "users.json"
IMAGES_DIR = DATA_DIR / "images"
MAX_BACKUPS = 5
BACKUP_SNAPSHOT_DIRNAME = "snapshots"
BACKUP_OBJECT_DIRNAME = "objects"
BACKUP_MANIFEST_FILENAME = "manifest.json"
BACKUP_DATABASE_FILENAME = "database.db"
BACKUP_MANIFEST_VERSION = 1
BACKUP_HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")

# DB_PATH is set dynamically per-user; default used for migrations at startup
DB_PATH = DATA_DIR / "librarium.db"

APP_VERSION = "2.2.0-beta"

SESSION_PACE_MIN_RGB = (239, 102, 97)
SESSION_PACE_AVERAGE_RGB = (255, 188, 66)
SESSION_PACE_MAX_RGB = (0, 182, 103)

FINISH_PLAN_MODE_DAILY = "daily"
FINISH_PLAN_MODE_WEEKLY = "weekly"
FINISH_PLAN_MODES = (FINISH_PLAN_MODE_DAILY, FINISH_PLAN_MODE_WEEKLY)


def _normalize_finish_plan_mode(value: object) -> str:
    mode = str(value or "").strip().lower()
    return mode if mode in FINISH_PLAN_MODES else FINISH_PLAN_MODE_DAILY

CHARACTER_IMPORTANCE_OPTIONS = (
    {"value": "Main", "label_key": "book.characterImportanceMain"},
    {"value": "Supporting", "label_key": "book.characterImportanceSupporting"},
    {"value": "Minor", "label_key": "book.characterImportanceMinor"},
    {"value": "Background", "label_key": "book.characterImportanceBackground"},
)
CHARACTER_ROLE_OPTIONS = (
    {"value": "Protagonist", "label_key": "book.characterRoleProtagonist"},
    {"value": "Antagonist", "label_key": "book.characterRoleAntagonist"},
    {"value": "Rival", "label_key": "book.characterRoleRival"},
    {"value": "Investigator", "label_key": "book.characterRoleInvestigator"},
    {"value": "Victim", "label_key": "book.characterRoleVictim"},
    {"value": "Suspect", "label_key": "book.characterRoleSuspect"},
    {"value": "Narrator", "label_key": "book.characterRoleNarrator"},
    {"value": "Mentor", "label_key": "book.characterRoleMentor"},
    {"value": "Love interest", "label_key": "book.characterRoleLoveInterest"},
    {"value": "Foil", "label_key": "book.characterRoleFoil"},
    {"value": "Confidant", "label_key": "book.characterRoleConfidant"},
    {"value": "Other", "label_key": "book.characterRoleOther"},
)
CHARACTER_IMPORTANCE_VALUES = {item["value"] for item in CHARACTER_IMPORTANCE_OPTIONS}
CHARACTER_ROLE_VALUES = {item["value"] for item in CHARACTER_ROLE_OPTIONS}
DEFAULT_CHARACTER_IMPORTANCE = "Supporting"
DEFAULT_CHARACTER_ROLES = ("Other",)


def _normalise_character_importance(value: str | None) -> str:
    value = (value or "").strip()
    return value if value in CHARACTER_IMPORTANCE_VALUES else DEFAULT_CHARACTER_IMPORTANCE


def _normalise_character_roles(raw_roles) -> list[str]:
    if isinstance(raw_roles, str):
        try:
            raw_roles = json.loads(raw_roles)
        except (TypeError, ValueError):
            raw_roles = []
    if not isinstance(raw_roles, (list, tuple, set)):
        raw_roles = []
    selected_roles = {str(role).strip() for role in raw_roles}
    roles = [item["value"] for item in CHARACTER_ROLE_OPTIONS if item["value"] in selected_roles]
    return roles or list(DEFAULT_CHARACTER_ROLES)


def _character_roles_from_request() -> list[str]:
    selected_roles = {
        role.strip() for role in request.form.getlist("roles") if role.strip()
    }
    return [item["value"] for item in CHARACTER_ROLE_OPTIONS if item["value"] in selected_roles]


def _character_form_values() -> tuple[str | None, list[str], str | None]:
    importance = request.form.get("importance", "").strip()
    if importance not in CHARACTER_IMPORTANCE_VALUES:
        return None, [], "A valid character importance is required."
    roles = _character_roles_from_request()
    if not roles:
        return importance, [], "At least one character role is required."
    return importance, roles, None


def _character_portrait_upload_values() -> tuple[list[tuple[int, bytes, bytes, str, str]], str | None]:
    portrait_files = request.files.getlist("portraits")
    if not any(portrait_file and portrait_file.filename for portrait_file in portrait_files):
        portrait_file = request.files.get("portrait")
        portrait_files = [portrait_file] if portrait_file else []

    uploads = []
    for index, portrait_file in enumerate(portrait_files):
        if not portrait_file or not portrait_file.filename:
            continue
        portrait_blob = portrait_file.read()
        portrait_thumb = _generate_thumbnail(portrait_blob)
        if not portrait_thumb:
            return [], "Character portrait must be a valid image."
        portrait_hash = hashlib.md5(portrait_blob).hexdigest()[:12]
        caption = request.form.get(f"new_portrait_description_{index}", "").strip()
        uploads.append((index, portrait_blob, portrait_thumb, portrait_hash, caption))
    return uploads, None


def _character_from_row(row: sqlite3.Row) -> dict:
    character = dict(row)
    character["importance"] = _normalise_character_importance(character.get("importance"))
    character["roles"] = _normalise_character_roles(character.get("roles"))
    character["deceased"] = bool(character.get("deceased"))
    character["has_portrait"] = bool(character.get("has_portrait"))
    character["portrait_hash"] = character.get("portrait_hash") or ""
    return character


def _attach_character_portraits(db: sqlite3.Connection, characters: list[dict]) -> None:
    if not characters:
        return

    character_ids = [int(character["id"]) for character in characters]
    placeholders = ",".join("?" for _ in character_ids)
    rows = db.execute(
        "SELECT id, character_id, display_order, caption, is_primary, portrait_hash "
        "FROM character_portraits "
        f"WHERE character_id IN ({placeholders}) "
        "ORDER BY character_id, is_primary DESC, display_order, id",
        character_ids,
    ).fetchall()
    portraits_by_character = {}
    for row in rows:
        portrait = dict(row)
        portrait["is_primary"] = bool(portrait["is_primary"])
        portrait["thumbnail_url"] = url_for(
            "character_portrait_image_thumbnail",
            portrait_id=portrait["id"],
            v=portrait["portrait_hash"] or "",
        )
        portraits_by_character.setdefault(portrait["character_id"], []).append(portrait)

    for character in characters:
        portraits = portraits_by_character.get(character["id"], [])
        if portraits and not any(portrait["is_primary"] for portrait in portraits):
            portraits[0]["is_primary"] = True
        primary = next((portrait for portrait in portraits if portrait["is_primary"]), None)
        character["portraits"] = portraits
        character["has_portrait"] = bool(primary)
        character["portrait_hash"] = primary["portrait_hash"] or "" if primary else ""


def _primary_character_portrait(db: sqlite3.Connection, character_id: int) -> sqlite3.Row | None:
    return db.execute(
        "SELECT id, portrait_hash, portrait_thumb FROM character_portraits "
        "WHERE character_id = ? ORDER BY is_primary DESC, display_order, id LIMIT 1",
        (character_id,),
    ).fetchone()


def _sync_character_primary_portrait(
    db: sqlite3.Connection,
    character_id: int,
    portrait_id: int | None,
) -> None:
    db.execute(
        "UPDATE character_portraits SET is_primary = 0 WHERE character_id = ?",
        (character_id,),
    )
    if portrait_id is None:
        db.execute(
            "UPDATE characters SET has_portrait = 0, portrait_hash = '', portrait_thumb = NULL "
            "WHERE id = ?",
            (character_id,),
        )
        return

    db.execute(
        "UPDATE character_portraits SET is_primary = 1 "
        "WHERE id = ? AND character_id = ?",
        (portrait_id, character_id),
    )
    row = db.execute(
        "SELECT portrait_hash, portrait_thumb FROM character_portraits "
        "WHERE id = ? AND character_id = ?",
        (portrait_id, character_id),
    ).fetchone()
    if not row:
        db.execute(
            "UPDATE characters SET has_portrait = 0, portrait_hash = '', portrait_thumb = NULL "
            "WHERE id = ?",
            (character_id,),
        )
        return
    db.execute(
        "UPDATE characters SET has_portrait = 1, portrait_hash = ?, portrait_thumb = ? "
        "WHERE id = ?",
        (row["portrait_hash"], row["portrait_thumb"], character_id),
    )


def _apply_character_portrait_form(
    db: sqlite3.Connection,
    character_id: int,
    uploads: list[tuple[int, bytes, bytes, str, str]],
) -> tuple[list[tuple[int, bytes]], list[int]]:
    existing_rows = db.execute(
        "SELECT id, display_order, caption, is_primary FROM character_portraits "
        "WHERE character_id = ? ORDER BY display_order, id",
        (character_id,),
    ).fetchall()
    existing_ids = {row["id"] for row in existing_rows}
    old_primary_id = next((row["id"] for row in existing_rows if row["is_primary"]), None)
    created_files = []
    removed_ids: set[int] = set()
    new_ids_by_index = {}
    managed = request.form.get("portrait_manager") == "1"

    if managed:
        for value in request.form.getlist("remove_portraits"):
            try:
                portrait_id = int(value)
            except (TypeError, ValueError):
                continue
            if portrait_id in existing_ids:
                removed_ids.add(portrait_id)
        if request.form.get("remove_portrait") == "1" and old_primary_id is not None:
            removed_ids.add(old_primary_id)

        for row in existing_rows:
            portrait_id = row["id"]
            caption_field = f"portrait_description_{portrait_id}"
            if portrait_id not in removed_ids and caption_field in request.form:
                db.execute(
                    "UPDATE character_portraits SET caption = ? WHERE id = ? AND character_id = ?",
                    (request.form.get(caption_field, "").strip(), portrait_id, character_id),
                )
        for portrait_id in removed_ids:
            db.execute(
                "DELETE FROM character_portraits WHERE id = ? AND character_id = ?",
                (portrait_id, character_id),
            )

        next_order = db.execute(
            "SELECT COALESCE(MAX(display_order), -1) + 1 FROM character_portraits WHERE character_id = ?",
            (character_id,),
        ).fetchone()[0]
        for index, blob, thumbnail, image_hash, caption in uploads:
            cursor = db.execute(
                "INSERT INTO character_portraits "
                "(character_id, display_order, caption, is_primary, portrait_hash, portrait_thumb) "
                "VALUES (?, ?, ?, 0, ?, ?)",
                (character_id, next_order, caption, image_hash, thumbnail),
            )
            new_ids_by_index[index] = int(cursor.lastrowid)
            created_files.append((int(cursor.lastrowid), blob))
            next_order += 1

        selected_id = None
        selected_value = request.form.get("primary_portrait", "")
        try:
            if selected_value.startswith("existing-"):
                selected_id = int(selected_value.removeprefix("existing-"))
            elif selected_value.startswith("new-"):
                selected_id = new_ids_by_index.get(int(selected_value.removeprefix("new-")))
        except ValueError:
            selected_id = None
    else:
        selected_id = old_primary_id
        if request.form.get("remove_portrait") == "1" and old_primary_id is not None:
            db.execute(
                "DELETE FROM character_portraits WHERE id = ? AND character_id = ?",
                (old_primary_id, character_id),
            )
            removed_ids.add(old_primary_id)
            selected_id = None

        next_order = db.execute(
            "SELECT COALESCE(MAX(display_order), -1) + 1 FROM character_portraits WHERE character_id = ?",
            (character_id,),
        ).fetchone()[0]
        primary_updated = False
        for index, blob, thumbnail, image_hash, caption in uploads:
            if selected_id is not None and not primary_updated:
                db.execute(
                    "UPDATE character_portraits SET portrait_hash = ?, portrait_thumb = ? "
                    "WHERE id = ? AND character_id = ?",
                    (image_hash, thumbnail, selected_id, character_id),
                )
                created_files.append((selected_id, blob))
                primary_updated = True
                continue
            cursor = db.execute(
                "INSERT INTO character_portraits "
                "(character_id, display_order, caption, is_primary, portrait_hash, portrait_thumb) "
                "VALUES (?, ?, ?, 0, ?, ?)",
                (character_id, next_order, caption, image_hash, thumbnail),
            )
            portrait_id = int(cursor.lastrowid)
            created_files.append((portrait_id, blob))
            if selected_id is None:
                selected_id = portrait_id
            next_order += 1

    remaining_rows = db.execute(
        "SELECT id, display_order, is_primary FROM character_portraits "
        "WHERE character_id = ? ORDER BY display_order, id",
        (character_id,),
    ).fetchall()
    remaining_ids = {row["id"] for row in remaining_rows}
    if selected_id not in remaining_ids:
        selected_id = next((row["id"] for row in remaining_rows if row["is_primary"]), None)
    if selected_id is None and remaining_rows:
        selected_id = remaining_rows[0]["id"]

    _sync_character_primary_portrait(db, character_id, selected_id)
    return created_files, sorted(removed_ids)


DICTIONARY_SOURCES = (
    {"key": "free_dictionary", "label": "Free Dictionary API", "label_key": "book.dictionarySourceFreeDictionary"},
    {"key": "wiktionary", "label": "Wiktionary", "label_key": "book.dictionarySourceWiktionary"},
)
DICTIONARY_LANGUAGES = (
    {"code": "en", "label": "English", "label_key": "book.dictionaryLanguageEnglish"},
    {"code": "es", "label": "Spanish", "label_key": "book.dictionaryLanguageSpanish"},
    {"code": "fr", "label": "French", "label_key": "book.dictionaryLanguageFrench"},
    {"code": "de", "label": "German", "label_key": "book.dictionaryLanguageGerman"},
    {"code": "it", "label": "Italian", "label_key": "book.dictionaryLanguageItalian"},
    {"code": "pt", "label": "Portuguese", "label_key": "book.dictionaryLanguagePortuguese"},
)
DICTIONARY_LANGUAGE_CODES = {item["code"] for item in DICTIONARY_LANGUAGES}
DICTIONARY_LANGUAGE_ALIASES = {
    item["label"].casefold(): item["code"] for item in DICTIONARY_LANGUAGES
}

TAXONOMY_FIELDS = (
    {
        "field": "genres",
        "filter_param": "genre",
        "label": "Genres",
        "label_key": "bookForm.genres",
        "placeholder": "Add a genre",
        "placeholder_key": "bookForm.addGenre",
        "description": "The broadest literary or factual category: what kind of book it is. Use only a few broad, reusable values.",
        "description_key": "bookForm.genreDescription",
        "cloud_key": "index.genreCloud",
        "csv_label": "Genre",
        "missing_key": "dash.noGenres",
        "missing_label": "books without genres",
    },
    {
        "field": "subgenres",
        "filter_param": "subgenre",
        "label": "Subgenres",
        "label_key": "bookForm.subgenres",
        "placeholder": "Add a subgenre",
        "placeholder_key": "bookForm.addSubgenre",
        "description": "A more specific literary, academic, or stylistic classification, including movements, disciplines, or national literatures.",
        "description_key": "bookForm.subgenreDescription",
        "cloud_key": "index.subgenreCloud",
        "csv_label": "Subgenre",
        "missing_key": "dash.noSubgenres",
        "missing_label": "books without subgenres",
    },
    {
        "field": "forms",
        "filter_param": "form",
        "label": "Forms",
        "label_key": "bookForm.forms",
        "placeholder": "Add a form",
        "placeholder_key": "bookForm.addForm",
        "description": "The way a work is written or presented, such as a novel, essay, diary, memoir, or letters.",
        "description_key": "bookForm.formDescription",
        "cloud_key": "index.formCloud",
        "csv_label": "Form",
        "missing_key": "dash.noForms",
        "missing_label": "books without forms",
    },
    {
        "field": "themes",
        "filter_param": "theme",
        "label": "Themes",
        "label_key": "bookForm.themes",
        "placeholder": "Add a theme",
        "placeholder_key": "bookForm.addTheme",
        "description": "Abstract ideas, emotions, values, conflicts, and philosophical questions explored by the work, never concrete people, places, events, or objects.",
        "description_key": "bookForm.themesDescription",
        "cloud_key": "index.themeCloud",
        "csv_label": "Theme",
        "missing_key": "dash.noThemes",
        "missing_label": "books without themes",
    },
    {
        "field": "settings",
        "filter_param": "setting",
        "label": "Settings",
        "label_key": "bookForm.settings",
        "placeholder": "Add a setting",
        "placeholder_key": "bookForm.addSetting",
        "description": "Geographical places or environments where the story happens or where the book's subject is situated. Do not use historical periods.",
        "description_key": "bookForm.settingDescription",
        "cloud_key": "index.settingCloud",
        "csv_label": "Setting",
        "missing_key": "dash.noSettings",
        "missing_label": "books without settings",
    },
    {
        "field": "historical_periods",
        "filter_param": "historical_period",
        "label": "Historical Periods",
        "label_key": "bookForm.historicalPeriods",
        "placeholder": "Add a historical period",
        "placeholder_key": "bookForm.addHistoricalPeriod",
        "description": "The most specific meaningful era or chronological period when the story or subject takes place.",
        "description_key": "bookForm.historicalPeriodDescription",
        "cloud_key": "index.historicalPeriodCloud",
        "csv_label": "Historical Period",
        "missing_key": "dash.noHistoricalPeriods",
        "missing_label": "books without historical periods",
    },
    {
        "field": "subjects",
        "filter_param": "subject",
        "label": "Subjects",
        "label_key": "bookForm.subjects",
        "placeholder": "Add a subject",
        "placeholder_key": "bookForm.addSubject",
        "description": "Concrete people, places, events, disciplines, works, institutions, species, or topics the book is about. Keep abstract ideas in Themes.",
        "description_key": "bookForm.subjectDescription",
        "cloud_key": "index.subjectCloud",
        "csv_label": "Subject",
        "missing_key": "dash.noSubjects",
        "missing_label": "books without subjects",
    },
    {
        "field": "audiences",
        "filter_param": "audience",
        "label": "Audiences",
        "label_key": "bookForm.audiences",
        "placeholder": "Add an audience",
        "placeholder_key": "bookForm.addAudience",
        "description": "The intended readership, such as children, young adults, adults, or academic readers; never the book's quality or difficulty.",
        "description_key": "bookForm.audienceDescription",
        "cloud_key": "index.audienceCloud",
        "csv_label": "Audience",
        "missing_key": "dash.noAudiences",
        "missing_label": "books without audiences",
    },
)
TAXONOMY_FIELD_NAMES = tuple(item["field"] for item in TAXONOMY_FIELDS)
TAXONOMY_FIELDS_BY_NAME = {item["field"]: item for item in TAXONOMY_FIELDS}
CONTROLLED_FORM_VALUES = (
    "Essay",
    "Guide",
    "Historical Monograph",
    "Novel",
    "Novella",
    "Short Story",
    "Memoir",
    "Letters",
    "Dialogue",
    "Interview",
    "Diary",
    "Treatise",
    "Speech",
)

app = Flask(__name__)
app.secret_key = "librarium-local-dev-key"
NAVIGATION_HISTORY_KEY = "_navigation_history"
NAVIGATION_HISTORY_LIMIT = 20

# ── HTML sanitiser (allowlist-based) ───────────────────────────────────
_ALLOWED_TAGS = frozenset({
    'b', 'strong', 'i', 'em', 'u', 's', 'h4',
    'ul', 'ol', 'li', 'a', 'br', 'p',
})
_ALLOWED_ATTRS = {'a': frozenset({'href'})}


class _Sanitiser(HTMLParser):
    """Strip tags and attributes not on the allowlist."""

    def __init__(self, allowed_tags=None, allowed_attrs=None):
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._tags = allowed_tags if allowed_tags is not None else _ALLOWED_TAGS
        self._attrs = allowed_attrs if allowed_attrs is not None else _ALLOWED_ATTRS

    def handle_starttag(self, tag, attrs):
        if tag not in self._tags:
            return
        allowed = self._attrs.get(tag, frozenset())
        safe_attrs = []
        for k, v in attrs:
            if k in allowed:
                if k == 'href' and v:
                    v_check = v.strip().lower()
                    if v_check.startswith('javascript:'):
                        continue
                safe_attrs.append(f'{k}="{v}"')
        if safe_attrs:
            self._parts.append(f'<{tag} {" ".join(safe_attrs)}>')
        else:
            self._parts.append(f'<{tag}>')

    def handle_endtag(self, tag):
        if tag in self._tags:
            self._parts.append(f'</{tag}>')

    def handle_data(self, data):
        from markupsafe import escape
        self._parts.append(str(escape(data)))

    def get_clean(self) -> str:
        return ''.join(self._parts)


def sanitize_html(raw: str) -> str:
    """Return *raw* with only safe HTML tags/attrs preserved."""
    s = _Sanitiser()
    s.feed(raw)
    return s.get_clean()


class _PlainTextExtractor(HTMLParser):
    """Extract readable text from dictionary API HTML fragments."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []

    def handle_data(self, data):
        self._parts.append(data)

    def get_text(self) -> str:
        return re.sub(r"\s+", " ", " ".join(self._parts)).strip()


def _dictionary_plain_text(raw: str) -> str:
    parser = _PlainTextExtractor()
    parser.feed(raw or "")
    return parser.get_text()


# ── Markdown renderer (for annotations) ────────────────────────────────
_MD_ALLOWED_TAGS = frozenset({
    'p', 'br', 'hr',
    'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
    'b', 'strong', 'i', 'em', 'u', 's', 'del',
    'ul', 'ol', 'li',
    'a', 'blockquote', 'code', 'pre',
})


def render_markdown(text: str) -> str:
    """Convert Markdown text to sanitized HTML."""
    if not text:
        return ""
    # Strikethrough: ~~text~~ → <del>text</del>
    text = re.sub(r'~~(.+?)~~', r'<del>\1</del>', text, flags=re.DOTALL)
    normalized_lines = []
    in_fenced_code = False
    for line in text.splitlines():
        stripped = line.strip()
        if re.match(r"^(`{3,}|~{3,})(?:\s|$)", stripped):
            in_fenced_code = not in_fenced_code
        if stripped == "---" and not in_fenced_code:
            if normalized_lines and normalized_lines[-1] != "":
                normalized_lines.append("")
            normalized_lines.extend((line, ""))
        else:
            normalized_lines.append(line)
    text = "\n".join(normalized_lines)
    md = _markdown_lib.Markdown(extensions=['fenced_code', 'nl2br', 'sane_lists'])
    html = md.convert(text)
    s = _Sanitiser(allowed_tags=_MD_ALLOWED_TAGS)
    s.feed(html)
    return s.get_clean()


# ── Database Validation & Recovery ──────────────────────────────────────
def validate_and_restore_db() -> None:
    """Check database integrity at startup; restore from backup if corrupted.

    If the database file doesn't exist (first run), this is a no-op.
    If it exists but is corrupted, the latest backup is restored,
    overwriting the corrupted file.
    """
    if not DB_PATH.exists():
        return  # First run, database will be created by Flask

    try:
        # Try to open and verify the database
        db = sqlite3.connect(str(DB_PATH))
        try:
            # PRAGMA integrity_check returns 'ok' if healthy, error details otherwise
            result = db.execute("PRAGMA integrity_check").fetchone()
        finally:
            db.close()
        if result[0] == "ok":
            return  # Database is healthy
    except Exception as e:
        print(f"⚠️  Database health check failed: {e}")

    # Database is corrupted; restore from the latest complete snapshot.
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    username = _get_current_username()
    snapshot = _find_latest_backup_snapshot(BACKUP_DIR, username)
    if snapshot:
        latest_backup = snapshot / BACKUP_DATABASE_FILENAME
        print(f"⚠️  Database corrupted. Restoring from snapshot: {snapshot.name}")

        corrupted_file = DB_PATH.with_stem(DB_PATH.stem + "_corrupted")
        DB_PATH.rename(corrupted_file)
        print(f"    Corrupted database moved to: {corrupted_file.name}")

        shutil.copy2(str(latest_backup), str(DB_PATH))
        if not _restore_images_from_snapshot(snapshot, username):
            print("    Database restored, but some image files could not be restored.")
        print(f"    Restored successfully from {snapshot.name}")
        return

    # Fall back to backups created before image snapshots were introduced.
    backups = sorted(BACKUP_DIR.glob("librarium_*.db"))
    
    if not backups:
        print("⚠️  Database is corrupted but no backups available.")
        print("    Your database is at:", DB_PATH)
        print("    You may need to manually restore or reset.")
        return

    latest_backup = backups[-1]
    print(f"⚠️  Database corrupted. Restoring from: {latest_backup.name}")
    
    # Restore by copying the latest backup over the corrupted database
    # First, backup the corrupted file for analysis
    corrupted_file = DB_PATH.with_stem(DB_PATH.stem + "_corrupted")
    DB_PATH.rename(corrupted_file)
    print(f"    Corrupted database moved to: {corrupted_file.name}")
    
    # Restore from backup
    shutil.copy2(str(latest_backup), str(DB_PATH))
    print(f"    Restored successfully from {latest_backup.name}")


# ── Backup ───────────────────────────────────────────────────────────────
def backup_database(*, skip_if_recent: bool = True) -> str | None:
    """Create a database and incremental image snapshot.

    Uses SQLite's Online Backup API so the copy is always consistent,
    even when the database is in WAL mode.
    Skips silently if the DB file does not exist yet.
    When *skip_if_recent* is True (startup call), skips if a backup from
    the current date already exists.  Manual calls pass False to always
    create a new backup.
    Image bytes are stored once in a shared content-addressed object store;
    each snapshot manifest records the image version for every relative path.
    Returns the snapshot database path relative to BACKUP_DIR, or None if
    skipped.
    """
    if not DB_PATH.exists():
        return None

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    username = _get_current_username()
    snapshots_dir = _backup_snapshots_dir(BACKUP_DIR, username)
    snapshots_dir.mkdir(parents=True, exist_ok=True)

    if skip_if_recent:
        today_prefix = f"librarium_{date.today().isoformat()}"
        if any(
            snapshot.name.startswith(today_prefix)
            for snapshot in _iter_backup_snapshots(BACKUP_DIR, username)
        ):
            return None  # already backed up today

    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S-%f")
    snapshot_name = f"librarium_{stamp}"
    snapshot_dir = snapshots_dir / snapshot_name
    snapshot_dir.mkdir(parents=True, exist_ok=False)
    backup_file = snapshot_dir / BACKUP_DATABASE_FILENAME

    try:
        # Use the Online Backup API for a safe, consistent database copy.
        src = sqlite3.connect(str(DB_PATH))
        dst = sqlite3.connect(str(backup_file))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()

        images = _create_image_backup_manifest(BACKUP_DIR, username)
        manifest = {
            "version": BACKUP_MANIFEST_VERSION,
            "user": username,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "images": images,
        }
        (snapshot_dir / BACKUP_MANIFEST_FILENAME).write_text(
            json.dumps(manifest, indent=2, sort_keys=True),
            encoding="utf-8",
        )
    except Exception:
        shutil.rmtree(snapshot_dir, ignore_errors=True)
        raise

    _prune_backup_snapshots(BACKUP_DIR, username)

    return snapshot_dir.relative_to(BACKUP_DIR).as_posix() + f"/{BACKUP_DATABASE_FILENAME}"


def _backup_snapshots_dir(backup_dir: Path, username: str) -> Path:
    """Return the per-user directory containing complete backup snapshots."""
    return Path(backup_dir) / BACKUP_SNAPSHOT_DIRNAME / _sanitize_username(username)


def _backup_objects_dir(backup_dir: Path) -> Path:
    """Return the shared content-addressed image object directory."""
    return Path(backup_dir) / BACKUP_OBJECT_DIRNAME / "sha256"


def _iter_backup_snapshots(backup_dir: Path, username: str) -> list[Path]:
    """Return complete snapshots for one user in chronological order."""
    root = _backup_snapshots_dir(backup_dir, username)
    if not root.is_dir():
        return []
    snapshots = []
    for candidate in root.iterdir():
        if not candidate.is_dir() or not candidate.name.startswith("librarium_"):
            continue
        if not (candidate / BACKUP_DATABASE_FILENAME).is_file():
            continue
        if _read_backup_manifest(candidate) is None:
            continue
        snapshots.append(candidate)
    return sorted(snapshots, key=lambda path: path.name)


def _iter_all_backup_snapshots(backup_dir: Path) -> list[Path]:
    """Return complete snapshots for every user in a backup directory."""
    root = Path(backup_dir) / BACKUP_SNAPSHOT_DIRNAME
    if not root.is_dir():
        return []
    snapshots = []
    for user_root in root.iterdir():
        if user_root.is_dir():
            snapshots.extend(_iter_backup_snapshots(backup_dir, user_root.name))
    return snapshots


def _find_latest_backup_snapshot(backup_dir: Path, username: str) -> Path | None:
    """Return the newest complete snapshot for a user, if one exists."""
    snapshots = _iter_backup_snapshots(backup_dir, username)
    return snapshots[-1] if snapshots else None


def _read_backup_manifest(snapshot_dir: Path) -> dict | None:
    """Read and minimally validate a snapshot manifest."""
    manifest_path = snapshot_dir / BACKUP_MANIFEST_FILENAME
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return None
    if not isinstance(manifest, dict):
        return None
    if manifest.get("version") != BACKUP_MANIFEST_VERSION:
        return None
    if not isinstance(manifest.get("images"), dict):
        return None
    return manifest


def _hash_image_file(path: Path) -> str:
    """Return the SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as image_file:
        for chunk in iter(lambda: image_file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _image_object_path(backup_dir: Path, digest: str) -> Path:
    """Return the object-store path for an image digest."""
    return _backup_objects_dir(backup_dir) / digest[:2] / digest


def _ensure_image_object(source: Path, object_path: Path, digest: str) -> None:
    """Copy a new image object atomically and verify its digest."""
    if object_path.is_file():
        return
    object_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = object_path.with_name(
        f".{object_path.name}.{uuid_module.uuid4().hex}.tmp"
    )
    try:
        shutil.copy2(source, temporary)
        if _hash_image_file(temporary) != digest:
            raise OSError(f"Image changed while backing up: {source}")
        temporary.replace(object_path)
    finally:
        temporary.unlink(missing_ok=True)


def _create_image_backup_manifest(backup_dir: Path, username: str) -> dict[str, str]:
    """Store new image content and return path-to-digest manifest entries."""
    image_root = _user_images_dir(username)
    manifest = {}
    if not image_root.is_dir():
        return manifest

    for image_path in sorted(image_root.rglob("*")):
        if not image_path.is_file():
            continue
        relative_path = image_path.relative_to(image_root)
        if any(part.startswith(".") for part in relative_path.parts):
            continue
        try:
            digest = _hash_image_file(image_path)
        except FileNotFoundError:
            continue
        _ensure_image_object(image_path, _image_object_path(backup_dir, digest), digest)
        manifest[relative_path.as_posix()] = digest
    return manifest


def _safe_backup_relative_path(value: object) -> Path | None:
    """Return a safe relative image path from a manifest entry."""
    if not isinstance(value, str) or not value:
        return None
    relative_path = Path(value)
    if relative_path.is_absolute() or ".." in relative_path.parts:
        return None
    if any(not part or part.startswith(".") for part in relative_path.parts):
        return None
    return relative_path


def _restore_images_from_snapshot(snapshot_dir: Path, username: str) -> bool:
    """Restore a snapshot's image tree and remove files absent from its manifest."""
    manifest = _read_backup_manifest(snapshot_dir)
    if manifest is None:
        return False
    manifest_user = manifest.get("user")
    if manifest_user and manifest_user != username:
        return False

    image_root = _user_images_dir(username)
    expected_paths = set()
    complete = True
    for relative_value, digest in sorted(manifest["images"].items()):
        relative_path = _safe_backup_relative_path(relative_value)
        if relative_path is None or not isinstance(digest, str) or not BACKUP_HASH_PATTERN.fullmatch(digest):
            complete = False
            print(f"    Skipping unsafe image manifest entry: {relative_value}")
            continue

        object_path = _image_object_path(BACKUP_DIR, digest)
        if not object_path.is_file():
            complete = False
            print(f"    Missing image backup object: {digest}")
            continue
        try:
            if _hash_image_file(object_path) != digest:
                complete = False
                print(f"    Corrupt image backup object: {digest}")
                continue
            destination = image_root / relative_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            temporary = destination.with_name(
                f".{destination.name}.{uuid_module.uuid4().hex}.restore"
            )
            try:
                shutil.copy2(object_path, temporary)
                temporary.replace(destination)
            finally:
                temporary.unlink(missing_ok=True)
            expected_paths.add(relative_path)
        except OSError as error:
            complete = False
            print(f"    Could not restore image {relative_value}: {error}")

    if not complete:
        return False

    for current_path in image_root.rglob("*"):
        if not current_path.is_file():
            continue
        relative_path = current_path.relative_to(image_root)
        if any(part.startswith(".") for part in relative_path.parts):
            continue
        if relative_path not in expected_paths:
            current_path.unlink()

    for directory in sorted(
        (path for path in image_root.rglob("*") if path.is_dir()),
        key=lambda path: len(path.parts),
        reverse=True,
    ):
        try:
            directory.rmdir()
        except OSError:
            pass
    return True


def _prune_backup_snapshots(backup_dir: Path, username: str) -> None:
    """Keep recent snapshots and remove unreferenced image objects."""
    user_root = _backup_snapshots_dir(backup_dir, username)
    all_user_snapshots = sorted(
        (
            path for path in user_root.iterdir()
            if path.is_dir() and path.name.startswith("librarium_")
        ),
        key=lambda path: path.name,
    ) if user_root.is_dir() else []
    for old_snapshot in all_user_snapshots[:-MAX_BACKUPS]:
        shutil.rmtree(old_snapshot, ignore_errors=True)

    referenced_hashes = set()
    for snapshot in _iter_all_backup_snapshots(backup_dir):
        manifest = _read_backup_manifest(snapshot)
        if not manifest:
            continue
        referenced_hashes.update(
            digest for digest in manifest["images"].values()
            if isinstance(digest, str) and BACKUP_HASH_PATTERN.fullmatch(digest)
        )

    objects_root = _backup_objects_dir(backup_dir)
    if not objects_root.is_dir():
        return
    for object_path in objects_root.rglob("*"):
        if object_path.is_file() and BACKUP_HASH_PATTERN.fullmatch(object_path.name):
            if object_path.name not in referenced_hashes:
                object_path.unlink(missing_ok=True)
    for directory in sorted(
        (path for path in objects_root.rglob("*") if path.is_dir()),
        key=lambda path: len(path.parts),
        reverse=True,
    ):
        try:
            directory.rmdir()
        except OSError:
            pass


# ── User management ──────────────────────────────────────────────────────
def _sanitize_username(name: str) -> str:
    """Convert a display name to a safe filename component (lowercase, alnum only)."""
    return re.sub(r"[^a-z0-9]", "", name.lower().strip())


def _get_current_username() -> str:
    """Return the sanitized username for the currently active DB."""
    # DB_PATH is e.g. …/jqnoc.db → stem is "jqnoc"
    return DB_PATH.stem


def _user_images_dir(username: str | None = None) -> Path:
    """Return the images directory for a user, creating it if needed."""
    slug = username or _get_current_username()
    d = IMAGES_DIR / slug
    d.mkdir(parents=True, exist_ok=True)
    return d


def _cover_path(book_id: str, username: str | None = None) -> Path:
    """Return the filesystem path for a book's full-size cover."""
    return _user_images_dir(username) / "covers" / f"{book_id}.webp"


def _author_photo_path(author_name: str, username: str | None = None) -> Path:
    """Return the filesystem path for an author's full-size photo."""
    slug = re.sub(r"[^a-z0-9]", "_", author_name.lower().strip())
    return _user_images_dir(username) / "authors" / f"{slug}.webp"


def _character_portrait_path(portrait_id: int | str, username: str | None = None) -> Path:
    """Return the filesystem path for a full-size character portrait."""
    return _user_images_dir(username) / "characters" / f"{portrait_id}.webp"


def _save_image_file(dest: Path, blob: bytes) -> None:
    """Write a full-size image to the local AppData filesystem."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    temporary = dest.with_name(f".{dest.name}.{uuid_module.uuid4().hex}.tmp")
    try:
        temporary.write_bytes(blob)
        temporary.replace(dest)
    finally:
        temporary.unlink(missing_ok=True)


def _delete_image_file(path: Path) -> None:
    """Remove a full-size image from the local AppData filesystem."""
    if path.exists():
        path.unlink()


def _load_users() -> dict:
    """Load users.json or return default structure."""
    if USERS_FILE.exists():
        try:
            data = json.loads(USERS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "users" in data:
                return data
        except (json.JSONDecodeError, OSError):
            pass
    return {"users": [], "last_user": ""}


def _find_user(username: str) -> dict | None:
    """Return the stored user entry matching *username*, or None."""
    for user in _load_users().get("users", []):
        if user.get("name") == username:
            return user
    return None


def _get_default_user(users_data: dict | None = None) -> str:
    """Return the best default user name from users.json."""
    data = users_data or _load_users()
    users = data.get("users", [])
    if not users:
        return ""
    last = data.get("last_user", "")
    if last and any(u.get("name") == last for u in users):
        return last
    return users[0].get("name", "")


def _get_valid_current_user() -> str:
    """Return the current user cookie only when it matches a registered user."""
    current_user = request.cookies.get("librarium_user", "").strip()
    if not current_user:
        return ""
    return current_user if _find_user(current_user) else ""


def _save_users(data: dict) -> None:
    """Save users.json locally."""
    USERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    USERS_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def _get_user_db_path(username: str) -> Path:
    """Return the DB file path for a given user display name."""
    slug = _sanitize_username(username)
    if not slug:
        slug = "default"
    return DATA_DIR / f"{slug}.db"


def _get_user_backup_dir(username: str) -> Path:
    """Return the backup directory for a user (may be overridden in users.json)."""
    users_data = _load_users()
    for u in users_data["users"]:
        if u["name"] == username and u.get("backup_dir"):
            custom = Path(u["backup_dir"])
            if custom.is_absolute():
                return custom
    return BACKUP_DIR


def _set_active_user_db(username: str) -> None:
    """Set the global DB_PATH and BACKUP_DIR for the given user."""
    global DB_PATH, BACKUP_DIR
    DB_PATH = _get_user_db_path(username)
    BACKUP_DIR = _get_user_backup_dir(username)


def _migrate_legacy_db() -> None:
    """If a legacy librarium.db exists in DATA_DIR and no users exist yet,
    offer it as the default user's database."""
    legacy = DATA_DIR / "librarium.db"
    if not legacy.exists():
        return
    users_data = _load_users()
    if users_data["users"]:
        return  # already have users
    # Will be handled by the first-time user creation UI


def init_schema() -> None:
    """Create all tables with full schema (idempotent). Used for new user databases.

    All CREATE TABLE statements use IF NOT EXISTS, so this is safe to call on an
    already-migrated database — it becomes a no-op in that case.
    """
    db = sqlite3.connect(str(DB_PATH))
    db.execute("PRAGMA foreign_keys=OFF")
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS libraries (
            id   INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            slug TEXT NOT NULL UNIQUE
        );

        CREATE TABLE IF NOT EXISTS sources (
            id                      TEXT    PRIMARY KEY,
            type                    TEXT    NOT NULL DEFAULT '',
            name                    TEXT    NOT NULL DEFAULT '',
            location                TEXT    NOT NULL DEFAULT '',
            address                 TEXT    NOT NULL DEFAULT '',
            latitude                TEXT    NOT NULL DEFAULT '',
            longitude               TEXT    NOT NULL DEFAULT '',
            start_date              TEXT    NOT NULL DEFAULT '',
            end_date                TEXT    NOT NULL DEFAULT '',
            is_permanently_closed   INTEGER NOT NULL DEFAULT 0,
            url                     TEXT    NOT NULL DEFAULT '',
            notes                   TEXT    NOT NULL DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS series (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT    NOT NULL,
            library_id INTEGER NOT NULL REFERENCES libraries(id),
            UNIQUE(name, library_id)
        );

        CREATE TABLE IF NOT EXISTS books (
            id                        TEXT    PRIMARY KEY,
            name                      TEXT    NOT NULL DEFAULT '',
            author                    TEXT    NOT NULL DEFAULT '',
            slug                      TEXT    NOT NULL DEFAULT '',
            language                  TEXT    NOT NULL DEFAULT '',
            original_title            TEXT    NOT NULL DEFAULT '',
            original_language         TEXT    NOT NULL DEFAULT '',
            original_publication_date TEXT    NOT NULL DEFAULT '',
            publication_date           TEXT    NOT NULL DEFAULT '',
            isbn                      TEXT    NOT NULL DEFAULT '',
            pages                     INTEGER NOT NULL DEFAULT 0,
            starting_page             INTEGER NOT NULL DEFAULT 0,
            publisher                 TEXT    NOT NULL DEFAULT '',
            genre                     TEXT    NOT NULL DEFAULT '',
            summary                   TEXT    NOT NULL DEFAULT '',
            translator                TEXT    NOT NULL DEFAULT '',
            illustrator               TEXT    NOT NULL DEFAULT '',
            editor                    TEXT    NOT NULL DEFAULT '',
            foreword_author           TEXT    NOT NULL DEFAULT '',
            epilogue_author           TEXT    NOT NULL DEFAULT '',
            contributing_author       TEXT    NOT NULL DEFAULT '',
            status                    TEXT    NOT NULL DEFAULT 'reading',
            source_type               TEXT    NOT NULL DEFAULT '',
            source_id                 TEXT    NOT NULL DEFAULT '',
            purchase_date             TEXT    NOT NULL DEFAULT '',
            purchase_price            TEXT    NOT NULL DEFAULT '',
            borrowed_start            TEXT    NOT NULL DEFAULT '',
            borrowed_end              TEXT    NOT NULL DEFAULT '',
            has_cover                 INTEGER NOT NULL DEFAULT 0,
            cover                     BLOB    DEFAULT NULL,
            is_gift                   INTEGER NOT NULL DEFAULT 0,
            cover_color               TEXT    NOT NULL DEFAULT '',
            cover_palette             TEXT    NOT NULL DEFAULT '[]',
            cover_hash                TEXT    NOT NULL DEFAULT '',
            library_id                INTEGER NOT NULL DEFAULT 1 REFERENCES libraries(id),
            subtitle                  TEXT    NOT NULL DEFAULT '',
            series_id                 INTEGER REFERENCES series(id) ON DELETE SET NULL,
            series_index              TEXT    NOT NULL DEFAULT '',
            work_id                   TEXT    DEFAULT NULL,
            is_primary_edition        INTEGER NOT NULL DEFAULT 1,
            format                    TEXT    DEFAULT 'paper',
            binding                   TEXT    DEFAULT NULL,
            audio_format              TEXT    DEFAULT NULL,
            total_time_seconds        INTEGER DEFAULT NULL,
            cover_thumb               BLOB    DEFAULT NULL,
            tags                      TEXT    NOT NULL DEFAULT '',
            genres                    TEXT    NOT NULL DEFAULT '',
            subgenres                 TEXT    NOT NULL DEFAULT '',
            forms                     TEXT    NOT NULL DEFAULT '',
            themes                    TEXT    NOT NULL DEFAULT '',
            settings                  TEXT    NOT NULL DEFAULT '',
            historical_periods        TEXT    NOT NULL DEFAULT '',
            subjects                  TEXT    NOT NULL DEFAULT '',
            audiences                 TEXT    NOT NULL DEFAULT '',
            expected_finish_date      TEXT    NOT NULL DEFAULT '',
            finish_plan_mode          TEXT    NOT NULL DEFAULT 'daily'
        );

        CREATE TABLE IF NOT EXISTS work_taxonomy (
            work_id            TEXT PRIMARY KEY,
            genres             TEXT NOT NULL DEFAULT '',
            subgenres          TEXT NOT NULL DEFAULT '',
            forms              TEXT NOT NULL DEFAULT '',
            themes             TEXT NOT NULL DEFAULT '',
            settings           TEXT NOT NULL DEFAULT '',
            historical_periods TEXT NOT NULL DEFAULT '',
            subjects           TEXT NOT NULL DEFAULT '',
            audiences          TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS authors (
            name        TEXT    PRIMARY KEY,
            photo       BLOB,
            has_photo   INTEGER NOT NULL DEFAULT 0,
            birth_date  TEXT    NOT NULL DEFAULT '',
            birth_place TEXT    NOT NULL DEFAULT '',
            death_date  TEXT    NOT NULL DEFAULT '',
            death_place TEXT    NOT NULL DEFAULT '',
            biography   TEXT    NOT NULL DEFAULT '',
            photo_hash  TEXT    NOT NULL DEFAULT '',
            photo_thumb BLOB    DEFAULT NULL,
            gender      TEXT    NOT NULL DEFAULT 'unknown',
            canonical_author TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS readings (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            book_id        TEXT    NOT NULL REFERENCES books(id) ON DELETE CASCADE,
            reading_number INTEGER NOT NULL DEFAULT 1,
            status         TEXT    NOT NULL DEFAULT 'reading',
            notes          TEXT    NOT NULL DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS sessions (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            book_id          TEXT    NOT NULL REFERENCES books(id) ON DELETE CASCADE,
            date             TEXT    NOT NULL DEFAULT '',
            pages            INTEGER NOT NULL DEFAULT 0,
            duration_seconds INTEGER NOT NULL DEFAULT 0,
            reading_id       INTEGER REFERENCES readings(id) ON DELETE SET NULL,
            progress_pct     REAL    DEFAULT NULL,
            start_page       INTEGER DEFAULT NULL,
            end_page         INTEGER DEFAULT NULL
        );

        CREATE TABLE IF NOT EXISTS periods (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            book_id          TEXT    NOT NULL REFERENCES books(id) ON DELETE CASCADE,
            start_date       TEXT    NOT NULL DEFAULT '',
            end_date         TEXT    NOT NULL DEFAULT '',
            pages            INTEGER NOT NULL DEFAULT 0,
            note             TEXT    NOT NULL DEFAULT '',
            reading_id       INTEGER REFERENCES readings(id) ON DELETE SET NULL,
            progress_pct     REAL    DEFAULT NULL,
            duration_seconds INTEGER DEFAULT NULL
        );

        CREATE TABLE IF NOT EXISTS ratings (
            book_id       TEXT    NOT NULL REFERENCES books(id) ON DELETE CASCADE,
            dimension_key TEXT    NOT NULL,
            value         INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (book_id, dimension_key)
        );

        CREATE TABLE IF NOT EXISTS book_series (
            book_id      TEXT    NOT NULL REFERENCES books(id) ON DELETE CASCADE,
            series_id    INTEGER NOT NULL REFERENCES series(id) ON DELETE CASCADE,
            series_index TEXT    NOT NULL DEFAULT '',
            PRIMARY KEY (book_id, series_id)
        );

        CREATE TABLE IF NOT EXISTS quotes (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            book_id TEXT    NOT NULL REFERENCES books(id) ON DELETE CASCADE,
            text    TEXT    NOT NULL DEFAULT '',
            page    INTEGER DEFAULT NULL
        );

        CREATE TABLE IF NOT EXISTS annotations (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            book_id TEXT    NOT NULL REFERENCES books(id) ON DELETE CASCADE,
            text    TEXT    NOT NULL DEFAULT '',
            page    INTEGER DEFAULT NULL,
            date    TEXT DEFAULT NULL
        );

        CREATE TABLE IF NOT EXISTS words (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            book_id    TEXT    NOT NULL REFERENCES books(id) ON DELETE CASCADE,
            word       TEXT    NOT NULL DEFAULT '',
            definition TEXT    NOT NULL DEFAULT '',
            synonyms   TEXT    NOT NULL DEFAULT '',
            translation TEXT   NOT NULL DEFAULT '',
            translation_language TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS characters (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            book_id     TEXT    NOT NULL REFERENCES books(id) ON DELETE CASCADE,
            display_order INTEGER NOT NULL DEFAULT 0,
            name        TEXT    NOT NULL DEFAULT '',
            description TEXT    NOT NULL DEFAULT '',
            biography   TEXT    NOT NULL DEFAULT '',
            importance  TEXT    NOT NULL DEFAULT 'Supporting',
            roles       TEXT    NOT NULL DEFAULT '["Other"]',
            deceased    INTEGER NOT NULL DEFAULT 0,
            has_portrait INTEGER NOT NULL DEFAULT 0,
            portrait_hash TEXT NOT NULL DEFAULT '',
            portrait_thumb BLOB DEFAULT NULL
        );

        CREATE TABLE IF NOT EXISTS chapters (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            book_id      TEXT    NOT NULL REFERENCES books(id) ON DELETE CASCADE,
            name         TEXT    NOT NULL DEFAULT '',
            start_page   INTEGER NOT NULL,
            end_page     INTEGER NOT NULL,
            is_skippable INTEGER NOT NULL DEFAULT 0 CHECK(is_skippable IN (0, 1)),
            CHECK(start_page >= 1),
            CHECK(end_page >= start_page)
        );

        CREATE INDEX IF NOT EXISTS idx_chapters_book_page
            ON chapters(book_id, start_page, end_page, id);
    """)
    # Insert the default "Books" library for fresh databases
    if db.execute("SELECT COUNT(*) FROM libraries").fetchone()[0] == 0:
        db.execute("INSERT INTO libraries (name, slug) VALUES ('Books', 'books')")
    db.commit()
    db.execute("PRAGMA foreign_keys=ON")
    db.close()


def _run_all_migrations() -> None:
    """Run every migration in order. Used when creating / switching users."""
    init_schema()   # idempotent — creates tables if not present on new DBs
    migrate_add_readings()
    migrate_add_authors()
    migrate_add_cover_color()
    migrate_add_cover_palette()
    migrate_add_cover_hash()
    migrate_add_photo_hash()
    migrate_add_subtitle()
    migrate_add_libraries()
    migrate_add_series()
    migrate_book_series_m2m()
    migrate_add_editions()
    migrate_add_format()
    migrate_add_total_time()
    migrate_add_period_duration()
    migrate_add_cover_thumb()
    migrate_add_photo_thumb()
    migrate_shared_authors()
    migrate_shared_sources()
    migrate_add_author_gender()
    migrate_add_author_canonical_author()
    migrate_add_tags()
    migrate_normalize_genres()
    migrate_merge_genres_into_tags()
    migrate_add_annotations()
    migrate_add_annotation_date()
    migrate_rename_legacy_annotation_table()
    migrate_add_word_translations()
    migrate_add_word_synonyms()
    migrate_externalize_images()
    migrate_add_performance_indexes()
    migrate_remove_source_short_name()
    migrate_add_source_place_details()
    migrate_add_source_event_dates()
    migrate_add_genres()
    migrate_add_taxonomy_fields()
    migrate_add_work_taxonomy()
    migrate_add_contributor_fields()
    migrate_add_expected_finish_date()
    migrate_add_characters()
    migrate_add_character_order()
    migrate_add_character_metadata()
    migrate_add_character_portrait()
    migrate_add_character_deceased()
    migrate_add_session_page_range()
    migrate_add_finish_plan_mode()
    migrate_add_chapters()
    migrate_add_character_portrait_gallery()


# ── Migration: Add readings table ───────────────────────────────────────
def migrate_add_readings() -> None:
    """Add the readings table and link all existing sessions/periods."""
    if not DB_PATH.exists():
        return

    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=OFF")  # off during migration

    tables = [r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()]
    if "readings" in tables:
        db.close()
        return

    print("⏳ Migrating: adding readings table …")

    db.execute("""
        CREATE TABLE readings (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            book_id        TEXT    NOT NULL REFERENCES books(id) ON DELETE CASCADE,
            reading_number INTEGER NOT NULL DEFAULT 1,
            status         TEXT    NOT NULL DEFAULT 'reading',
            notes          TEXT    NOT NULL DEFAULT ''
        )
    """)

    # Add reading_id to sessions and periods
    db.execute(
        "ALTER TABLE sessions ADD COLUMN reading_id INTEGER "
        "REFERENCES readings(id) ON DELETE SET NULL"
    )
    db.execute(
        "ALTER TABLE periods ADD COLUMN reading_id INTEGER "
        "REFERENCES readings(id) ON DELETE SET NULL"
    )

    # Create one reading per book and link existing data
    all_books = db.execute("SELECT id, status FROM books").fetchall()
    for book in all_books:
        book_id = book["id"]
        status = book["status"] or "reading"
        db.execute(
            "INSERT INTO readings (book_id, reading_number, status) VALUES (?, 1, ?)",
            (book_id, status),
        )
        reading_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
        db.execute("UPDATE sessions SET reading_id = ? WHERE book_id = ?",
                   (reading_id, book_id))
        db.execute("UPDATE periods  SET reading_id = ? WHERE book_id = ?",
                   (reading_id, book_id))

    db.commit()
    db.close()
    print("✅ Migration complete – readings table created.")


# ── Migration: Add authors table ────────────────────────────────────────
def migrate_add_authors() -> None:
    """Add the authors table for storing author metadata & photos."""
    if not DB_PATH.exists():
        return

    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row

    tables = [r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()]
    if "authors" in tables:
        db.close()
        return

    print("⏳ Migrating: adding authors table …")
    db.execute("""
        CREATE TABLE authors (
            name        TEXT PRIMARY KEY,
            photo       BLOB,
            has_photo   INTEGER NOT NULL DEFAULT 0,
            birth_date  TEXT NOT NULL DEFAULT '',
            birth_place TEXT NOT NULL DEFAULT '',
            death_date  TEXT NOT NULL DEFAULT '',
            death_place TEXT NOT NULL DEFAULT '',
            biography   TEXT NOT NULL DEFAULT '',
            canonical_author TEXT NOT NULL DEFAULT ''
        )
    """)
    db.commit()
    db.close()
    print("✅ Migration complete – authors table created.")


# ── Migration: Add cover_color column ───────────────────────────────────
def migrate_add_cover_color() -> None:
    """Add cover_color column to books and backfill from existing covers."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    cols = [r[1] for r in db.execute("PRAGMA table_info(books)").fetchall()]
    if "cover_color" in cols:
        db.close()
        return
    print("⏳ Migrating: adding cover_color column …")
    db.execute("ALTER TABLE books ADD COLUMN cover_color TEXT NOT NULL DEFAULT ''")
    # Back-fill colours for existing covers
    rows = db.execute("SELECT id, cover FROM books WHERE has_cover = 1").fetchall()
    for row in rows:
        color = _extract_dominant_color(row["cover"])
        if color:
            db.execute("UPDATE books SET cover_color = ? WHERE id = ?", (color, row["id"]))
    db.commit()
    db.close()
    print("✅ Migration complete – cover_color column added.")


# ── Migration: Add cover_palette column ───────────────────────────────
def migrate_add_cover_palette() -> None:
    """Add cover_palette column to books and backfill from existing covers."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    cols = [r[1] for r in db.execute("PRAGMA table_info(books)").fetchall()]
    if "cover_palette" in cols:
        db.close()
        return
    print("⏳ Migrating: adding cover_palette column …")
    db.execute("ALTER TABLE books ADD COLUMN cover_palette TEXT NOT NULL DEFAULT '[]'")
    rows = db.execute("SELECT id, cover FROM books WHERE has_cover = 1").fetchall()
    for row in rows:
        palette = _extract_cover_palette(row["cover"])
        db.execute("UPDATE books SET cover_palette = ? WHERE id = ?",
                   (json.dumps(palette), row["id"]))
    db.commit()
    db.close()
    print("✅ Migration complete – cover_palette column added.")


# ── Migration: Add cover_hash column ────────────────────────────────────
def migrate_add_cover_hash() -> None:
    """Add cover_hash column to books and backfill from existing covers."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    cols = [r[1] for r in db.execute("PRAGMA table_info(books)").fetchall()]
    if "cover_hash" in cols:
        db.close()
        return
    print("⏳ Migrating: adding cover_hash column …")
    db.execute("ALTER TABLE books ADD COLUMN cover_hash TEXT NOT NULL DEFAULT ''")
    rows = db.execute("SELECT id, cover FROM books WHERE has_cover = 1").fetchall()
    for row in rows:
        if row["cover"]:
            h = hashlib.md5(row["cover"]).hexdigest()[:12]
            db.execute("UPDATE books SET cover_hash = ? WHERE id = ?", (h, row["id"]))
    db.commit()
    db.close()
    print("✅ Migration complete – cover_hash column added.")


# ── Migration: Add photo_hash column to authors ─────────────────────────
def migrate_add_photo_hash() -> None:
    """Add photo_hash column to authors and backfill from existing photos."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    cols = [r[1] for r in db.execute("PRAGMA table_info(authors)").fetchall()]
    if "photo_hash" in cols:
        db.close()
        return
    print("⏳ Migrating: adding photo_hash column …")
    db.execute("ALTER TABLE authors ADD COLUMN photo_hash TEXT NOT NULL DEFAULT ''")
    rows = db.execute("SELECT name, photo FROM authors WHERE has_photo = 1").fetchall()
    for row in rows:
        if row["photo"]:
            h = hashlib.md5(row["photo"]).hexdigest()[:12]
            db.execute("UPDATE authors SET photo_hash = ? WHERE name = ?", (h, row["name"]))
    db.commit()
    db.close()
    print("✅ Migration complete – photo_hash column added.")


# ── Migration: Add subtitle column ──────────────────────────────────────
def migrate_add_subtitle() -> None:
    """Add subtitle column to books table."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    cols = [r[1] for r in db.execute("PRAGMA table_info(books)").fetchall()]
    if "subtitle" in cols:
        db.close()
        return
    print("⏳ Migrating: adding subtitle column …")
    db.execute("ALTER TABLE books ADD COLUMN subtitle TEXT NOT NULL DEFAULT ''")
    db.commit()
    db.close()
    print("✅ Migration complete – subtitle column added.")


# ── Migration: Add libraries table ──────────────────────────────────────
def migrate_add_libraries() -> None:
    """Add multi-library support: libraries table + library_id on data tables."""
    if not DB_PATH.exists():
        return

    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=OFF")

    tables = [r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()]
    if "libraries" in tables:
        db.close()
        return

    print("⏳ Migrating: adding multi-library support …")

    # 1. Create libraries table
    db.execute("""
        CREATE TABLE libraries (
            id   INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            slug TEXT NOT NULL UNIQUE
        )
    """)

    # 2. Insert default "Books" library
    db.execute("INSERT INTO libraries (name, slug) VALUES ('Books', 'books')")
    default_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]

    # 3. Add library_id to books and sources
    db.execute(
        "ALTER TABLE books ADD COLUMN library_id INTEGER NOT NULL DEFAULT %d"
        " REFERENCES libraries(id)" % default_id
    )
    db.execute(
        "ALTER TABLE sources ADD COLUMN library_id INTEGER NOT NULL DEFAULT %d"
        " REFERENCES libraries(id)" % default_id
    )

    # 4. Recreate authors with (name, library_id) composite PK
    db.execute("""
        CREATE TABLE authors_new (
            name        TEXT NOT NULL,
            library_id  INTEGER NOT NULL REFERENCES libraries(id),
            photo       BLOB,
            has_photo   INTEGER NOT NULL DEFAULT 0,
            birth_date  TEXT NOT NULL DEFAULT '',
            birth_place TEXT NOT NULL DEFAULT '',
            death_date  TEXT NOT NULL DEFAULT '',
            death_place TEXT NOT NULL DEFAULT '',
            biography   TEXT NOT NULL DEFAULT '',
            photo_hash  TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (name, library_id)
        )
    """)
    db.execute(
        "INSERT INTO authors_new "
        "(name, library_id, photo, has_photo, birth_date, birth_place, "
        "death_date, death_place, biography, photo_hash) "
        "SELECT name, %d, photo, has_photo, birth_date, birth_place, "
        "death_date, death_place, biography, photo_hash FROM authors" % default_id
    )
    db.execute("DROP TABLE authors")
    db.execute("ALTER TABLE authors_new RENAME TO authors")

    db.commit()
    db.close()
    print("✅ Migration complete – multi-library support added.")


# ── Migration: Add series table ─────────────────────────────────────────
def migrate_add_series() -> None:
    """Add series table and series_id/series_index columns to books."""
    if not DB_PATH.exists():
        return

    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row

    tables = [r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()]
    if "series" not in tables:
        print("⏳ Migrating: adding series table …")
        db.execute("""
            CREATE TABLE series (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                name       TEXT    NOT NULL,
                library_id INTEGER NOT NULL REFERENCES libraries(id),
                UNIQUE(name, library_id)
            )
        """)
        db.commit()
        print("✅ Migration complete – series table created.")

    cols = [r[1] for r in db.execute("PRAGMA table_info(books)").fetchall()]
    if "series_id" not in cols:
        print("⏳ Migrating: adding series columns to books …")
        db.execute("ALTER TABLE books ADD COLUMN series_id INTEGER REFERENCES series(id) ON DELETE SET NULL")
        db.execute("ALTER TABLE books ADD COLUMN series_index TEXT NOT NULL DEFAULT ''")
        db.commit()
        print("✅ Migration complete – series columns added to books.")

    db.close()


# ── Migration: Add book_series junction table (many-to-many) ────────────
def migrate_book_series_m2m() -> None:
    """Create book_series junction table and migrate data from books columns."""
    if not DB_PATH.exists():
        return

    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row

    tables = [r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()]
    if "book_series" not in tables:
        print("⏳ Migrating: creating book_series junction table …")
        db.execute("""
            CREATE TABLE book_series (
                book_id   TEXT    NOT NULL REFERENCES books(id) ON DELETE CASCADE,
                series_id INTEGER NOT NULL REFERENCES series(id) ON DELETE CASCADE,
                series_index TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (book_id, series_id)
            )
        """)
        # Migrate existing data from books.series_id / books.series_index
        db.execute("""
            INSERT OR IGNORE INTO book_series (book_id, series_id, series_index)
            SELECT id, series_id, COALESCE(series_index, '')
            FROM books
            WHERE series_id IS NOT NULL
        """)
        db.commit()
        print("✅ Migration complete – book_series junction table created.")

    db.close()


def migrate_add_editions() -> None:
    """Add work_id and is_primary_edition columns to books for multi-edition support."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    cols = [r[1] for r in db.execute("PRAGMA table_info(books)").fetchall()]
    if "work_id" in cols:
        db.close()
        return
    print("⏳ Migrating: adding edition columns to books …")
    db.execute("ALTER TABLE books ADD COLUMN work_id TEXT DEFAULT NULL")
    db.execute("ALTER TABLE books ADD COLUMN is_primary_edition INTEGER NOT NULL DEFAULT 1")
    db.commit()
    db.close()
    print("✅ Migration complete – edition columns added.")


def migrate_add_format() -> None:
    """Add format, binding, and audio_format columns to books."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    cols = [r[1] for r in db.execute("PRAGMA table_info(books)").fetchall()]
    if "format" in cols:
        db.close()
        return
    print("⏳ Migrating: adding format columns to books …")
    db.execute("ALTER TABLE books ADD COLUMN format TEXT DEFAULT 'paper'")
    db.execute("ALTER TABLE books ADD COLUMN binding TEXT DEFAULT NULL")
    db.execute("ALTER TABLE books ADD COLUMN audio_format TEXT DEFAULT NULL")
    db.commit()
    db.close()
    print("✅ Migration complete – format columns added.")


def migrate_add_total_time() -> None:
    """Add total_time_seconds to books, progress_pct to sessions and periods."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    book_cols = [r[1] for r in db.execute("PRAGMA table_info(books)").fetchall()]
    sess_cols = [r[1] for r in db.execute("PRAGMA table_info(sessions)").fetchall()]
    per_cols  = [r[1] for r in db.execute("PRAGMA table_info(periods)").fetchall()]
    needed = False
    if "total_time_seconds" not in book_cols:
        needed = True
    if "progress_pct" not in sess_cols:
        needed = True
    if "progress_pct" not in per_cols:
        needed = True
    if not needed:
        db.close()
        return
    print("⏳ Migrating: adding total_time_seconds / progress_pct …")
    if "total_time_seconds" not in book_cols:
        db.execute("ALTER TABLE books ADD COLUMN total_time_seconds INTEGER DEFAULT NULL")
    if "progress_pct" not in sess_cols:
        db.execute("ALTER TABLE sessions ADD COLUMN progress_pct REAL DEFAULT NULL")
    if "progress_pct" not in per_cols:
        db.execute("ALTER TABLE periods ADD COLUMN progress_pct REAL DEFAULT NULL")
    db.commit()
    db.close()
    print("✅ Migration complete – total_time_seconds / progress_pct added.")


def migrate_add_session_page_range() -> None:
    """Add saved start and end pages to timed reading sessions."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    session_cols = [r[1] for r in db.execute("PRAGMA table_info(sessions)").fetchall()]
    if "start_page" in session_cols and "end_page" in session_cols:
        db.close()
        return
    print("⏳ Migrating: adding session page range …")
    if "start_page" not in session_cols:
        db.execute("ALTER TABLE sessions ADD COLUMN start_page INTEGER DEFAULT NULL")
    if "end_page" not in session_cols:
        db.execute("ALTER TABLE sessions ADD COLUMN end_page INTEGER DEFAULT NULL")
    db.commit()
    db.close()
    print("✅ Migration complete – session page range added.")


def migrate_add_period_duration() -> None:
    """Add duration_seconds to periods for audiobook/ebook time tracking."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    per_cols = [r[1] for r in db.execute("PRAGMA table_info(periods)").fetchall()]
    if "duration_seconds" in per_cols:
        db.close()
        return
    print("⏳ Migrating: adding duration_seconds to periods …")
    db.execute("ALTER TABLE periods ADD COLUMN duration_seconds INTEGER DEFAULT NULL")
    db.commit()
    db.close()
    print("✅ Migration complete – duration_seconds added to periods.")


def migrate_add_cover_thumb() -> None:
    """Add cover_thumb column to books for thumbnail images."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    cols = [r[1] for r in db.execute("PRAGMA table_info(books)").fetchall()]
    if "cover_thumb" in cols:
        db.close()
        return
    print("⏳ Migrating: adding cover_thumb to books …")
    db.execute("ALTER TABLE books ADD COLUMN cover_thumb BLOB DEFAULT NULL")
    # Backfill thumbnails for existing covers
    rows = db.execute("SELECT id, cover FROM books WHERE has_cover = 1 AND cover IS NOT NULL").fetchall()
    for row in rows:
        thumb = _generate_thumbnail(row["cover"])
        if thumb:
            db.execute("UPDATE books SET cover_thumb = ? WHERE id = ?", (thumb, row["id"]))
    db.commit()
    db.close()
    print(f"✅ Migration complete – cover_thumb added ({len(rows)} thumbnails generated).")


def migrate_add_photo_thumb() -> None:
    """Add photo_thumb column to authors for thumbnail images."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    cols = [r[1] for r in db.execute("PRAGMA table_info(authors)").fetchall()]
    if "photo_thumb" in cols:
        db.close()
        return
    print("⏳ Migrating: adding photo_thumb to authors …")
    db.execute("ALTER TABLE authors ADD COLUMN photo_thumb BLOB DEFAULT NULL")
    rows = db.execute("SELECT name, photo FROM authors WHERE has_photo = 1 AND photo IS NOT NULL").fetchall()
    for row in rows:
        thumb = _generate_thumbnail(row["photo"])
        if thumb:
            db.execute("UPDATE authors SET photo_thumb = ? WHERE name = ?", (thumb, row["name"]))
    db.commit()
    db.close()
    print(f"✅ Migration complete – photo_thumb added ({len(rows)} thumbnails generated).")


# ── Migration: Make authors shared across libraries ─────────────────────
def migrate_shared_authors() -> None:
    """Remove library_id from authors PK, merging duplicate entries."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=OFF")

    # Check if authors table still has library_id in its PK
    cols = [r[1] for r in db.execute("PRAGMA table_info(authors)").fetchall()]
    if "library_id" not in cols:
        db.close()
        return

    print(">> Migrating: making authors shared across libraries ...")

    # Collect all authors grouped by name, keeping the richest entry
    all_authors = db.execute("SELECT * FROM authors ORDER BY name").fetchall()
    merged: dict[str, dict] = {}
    for row in all_authors:
        name = row["name"]
        d = dict(row)
        if name not in merged:
            merged[name] = d
        else:
            # Keep whichever has more data (photo, bio, dates)
            existing = merged[name]
            if not existing.get("has_photo") and d.get("has_photo"):
                merged[name] = d
            elif not existing.get("biography") and d.get("biography"):
                merged[name]["biography"] = d["biography"]
            if not existing.get("birth_date") and d.get("birth_date"):
                merged[name]["birth_date"] = d["birth_date"]
            if not existing.get("birth_place") and d.get("birth_place"):
                merged[name]["birth_place"] = d["birth_place"]
            if not existing.get("death_date") and d.get("death_date"):
                merged[name]["death_date"] = d["death_date"]
            if not existing.get("death_place") and d.get("death_place"):
                merged[name]["death_place"] = d["death_place"]
            if not existing.get("canonical_author") and d.get("canonical_author"):
                merged[name]["canonical_author"] = d["canonical_author"]

    db.execute("DROP TABLE IF EXISTS authors")
    db.execute("""
        CREATE TABLE authors (
            name        TEXT PRIMARY KEY,
            photo       BLOB,
            has_photo   INTEGER NOT NULL DEFAULT 0,
            birth_date  TEXT NOT NULL DEFAULT '',
            birth_place TEXT NOT NULL DEFAULT '',
            death_date  TEXT NOT NULL DEFAULT '',
            death_place TEXT NOT NULL DEFAULT '',
            biography   TEXT NOT NULL DEFAULT '',
            photo_hash  TEXT NOT NULL DEFAULT '',
            photo_thumb BLOB DEFAULT NULL,
            gender      TEXT NOT NULL DEFAULT 'unknown',
            canonical_author TEXT NOT NULL DEFAULT ''
        )
    """)

    for name, d in merged.items():
        db.execute(
            "INSERT INTO authors (name, photo, has_photo, birth_date, birth_place, "
            "death_date, death_place, biography, photo_hash, photo_thumb, gender, canonical_author) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (name, d.get("photo"), d.get("has_photo", 0),
             d.get("birth_date", ""), d.get("birth_place", ""),
             d.get("death_date", ""), d.get("death_place", ""),
             d.get("biography", ""), d.get("photo_hash", ""),
             d.get("photo_thumb"), d.get("gender", "unknown"),
             d.get("canonical_author", "")),
        )

    db.commit()
    db.close()
    print(f">> Migration complete - authors shared ({len(merged)} unique authors).")


# ── Migration: Make sources shared across libraries ─────────────────────
def migrate_shared_sources() -> None:
    """Remove library_id column from sources table."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=OFF")

    cols = [r[1] for r in db.execute("PRAGMA table_info(sources)").fetchall()]
    if "library_id" not in cols:
        db.close()
        return

    print(">> Migrating: making sources shared across libraries ...")

    # Recreate sources without library_id, deduplicating by name
    all_sources = db.execute("SELECT * FROM sources ORDER BY name").fetchall()
    seen_names: dict[str, dict] = {}
    unique_sources: list[dict] = []
    for row in all_sources:
        d = dict(row)
        key = d["name"].strip().lower()
        if key not in seen_names:
            seen_names[key] = d
            unique_sources.append(d)

    db.execute("DROP TABLE IF EXISTS sources")
    db.execute("""
        CREATE TABLE sources (
            id                      TEXT    PRIMARY KEY,
            type                    TEXT    NOT NULL DEFAULT '',
            name                    TEXT    NOT NULL DEFAULT '',
            location                TEXT    NOT NULL DEFAULT '',
            address                 TEXT    NOT NULL DEFAULT '',
            latitude                TEXT    NOT NULL DEFAULT '',
            longitude               TEXT    NOT NULL DEFAULT '',
            is_permanently_closed   INTEGER NOT NULL DEFAULT 0,
            url                     TEXT    NOT NULL DEFAULT '',
            notes                   TEXT    NOT NULL DEFAULT ''
        )
    """)

    for s in unique_sources:
        name = (s.get("name") or "").strip() or (s.get("short_name") or "").strip()
        db.execute(
            "INSERT INTO sources (id, type, name, location, address, latitude, longitude, is_permanently_closed, url, notes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                s["id"],
                s.get("type", ""),
                name,
                s.get("location", ""),
                s.get("address", ""),
                s.get("latitude", ""),
                s.get("longitude", ""),
                1 if s.get("is_permanently_closed") else 0,
                s.get("url", ""),
                s.get("notes", ""),
            ),
        )

    db.commit()
    db.close()
    print(f">> Migration complete - sources shared ({len(unique_sources)} unique sources).")


# ── Migration: Add gender column to authors ─────────────────────────────
def migrate_add_author_gender() -> None:
    """Add gender column to authors table."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    cols = [r[1] for r in db.execute("PRAGMA table_info(authors)").fetchall()]
    if "gender" in cols:
        db.close()
        return
    print(">> Migrating: adding gender column to authors ...")
    db.execute("ALTER TABLE authors ADD COLUMN gender TEXT NOT NULL DEFAULT 'unknown'")
    db.commit()
    db.close()
    print(">> Migration complete - gender column added to authors.")


# ── Migration: Add canonical_author column to authors ──────────────────
def migrate_add_author_canonical_author() -> None:
    """Add canonical_author column to authors for pen name support."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    cols = [r[1] for r in db.execute("PRAGMA table_info(authors)").fetchall()]
    if "canonical_author" in cols:
        db.close()
        return
    print(">> Migrating: adding canonical_author column to authors ...")
    db.execute("ALTER TABLE authors ADD COLUMN canonical_author TEXT NOT NULL DEFAULT ''")
    db.commit()
    db.close()
    print(">> Migration complete - canonical_author column added to authors.")


# ── Migration: Add tags column to books ─────────────────────────────────
def migrate_add_tags() -> None:
    """Add tags column to books (semicolon-separated, like genre)."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    cols = [r[1] for r in db.execute("PRAGMA table_info(books)").fetchall()]
    if "tags" in cols:
        db.close()
        return
    print(">> Migrating: adding tags column to books ...")
    db.execute("ALTER TABLE books ADD COLUMN tags TEXT NOT NULL DEFAULT ''")
    db.commit()
    db.close()
    print(">> Migration complete - tags column added to books.")


# ── Migration: Add genres column to books ───────────────────────────────
def migrate_add_genres() -> None:
    """Add a separate, initially empty genres column to books."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    cols = [r[1] for r in db.execute("PRAGMA table_info(books)").fetchall()]
    if "genres" in cols:
        db.close()
        return
    print(">> Migrating: adding genres column to books ...")
    db.execute("ALTER TABLE books ADD COLUMN genres TEXT NOT NULL DEFAULT ''")
    db.commit()
    db.close()
    print(">> Migration complete - genres column added to books.")


# ── Migration: Add taxonomy classification columns ──────────────────────
def migrate_add_taxonomy_fields() -> None:
    """Add taxonomy fields and split the former Subgenres field from Forms."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    cols = [r[1] for r in db.execute("PRAGMA table_info(books)").fetchall()]
    themes_was_missing = "themes" not in cols
    legacy_forms_were_subgenres = "subgenres" not in cols and "forms" in cols
    added_columns: list[str] = []

    for column in TAXONOMY_FIELD_NAMES:
        if column == "genres" or column in cols:
            continue
        db.execute(f"ALTER TABLE books ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        added_columns.append(column)

    if themes_was_missing:
        db.execute("""
            UPDATE books
            SET themes = tags
            WHERE (themes IS NULL OR TRIM(themes) = '')
              AND tags IS NOT NULL
              AND TRIM(tags) != ''
        """)

    if legacy_forms_were_subgenres:
        db.execute("""
            UPDATE books
            SET subgenres = forms
            WHERE (subgenres IS NULL OR TRIM(subgenres) = '')
              AND forms IS NOT NULL
              AND TRIM(forms) != ''
        """)
        db.execute("UPDATE books SET forms = '' WHERE forms IS NOT NULL AND TRIM(forms) != ''")

    if added_columns or themes_was_missing or legacy_forms_were_subgenres:
        db.commit()
        print(">> Migration complete - taxonomy classification fields added.")
    db.close()


def migrate_add_work_taxonomy() -> None:
    """Move classification for linked editions into one shared work record."""
    if not DB_PATH.exists():
        return

    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    db.execute("""
        CREATE TABLE IF NOT EXISTS work_taxonomy (
            work_id            TEXT PRIMARY KEY,
            genres             TEXT NOT NULL DEFAULT '',
            subgenres          TEXT NOT NULL DEFAULT '',
            forms              TEXT NOT NULL DEFAULT '',
            themes             TEXT NOT NULL DEFAULT '',
            settings           TEXT NOT NULL DEFAULT '',
            historical_periods TEXT NOT NULL DEFAULT '',
            subjects           TEXT NOT NULL DEFAULT '',
            audiences          TEXT NOT NULL DEFAULT ''
        )
    """)

    taxonomy_columns = ", ".join(TAXONOMY_FIELD_NAMES)
    work_ids = [
        row["work_id"]
        for row in db.execute(
            "SELECT DISTINCT work_id FROM books WHERE work_id IS NOT NULL AND TRIM(work_id) != ''"
        ).fetchall()
    ]
    for work_id in work_ids:
        values = {field: [] for field in TAXONOMY_FIELD_NAMES}
        existing = db.execute(
            f"SELECT {taxonomy_columns} FROM work_taxonomy WHERE work_id = ?",
            (work_id,),
        ).fetchone()
        if existing:
            for field in TAXONOMY_FIELD_NAMES:
                values[field].append(existing[field] or "")

        for book in db.execute(
            f"SELECT {taxonomy_columns} FROM books WHERE work_id = ?",
            (work_id,),
        ).fetchall():
            for field in TAXONOMY_FIELD_NAMES:
                values[field].append(book[field] or "")

        normalized = {
            field: _merge_taxonomy_values(values[field])
            for field in TAXONOMY_FIELD_NAMES
        }
        db.execute(
            f"INSERT INTO work_taxonomy (work_id, {taxonomy_columns}) "
            f"VALUES (?, {','.join('?' for _ in TAXONOMY_FIELD_NAMES)}) "
            f"ON CONFLICT(work_id) DO UPDATE SET "
            + ", ".join(f"{field}=excluded.{field}" for field in TAXONOMY_FIELD_NAMES),
            (work_id, *(normalized[field] for field in TAXONOMY_FIELD_NAMES)),
        )
        db.execute(
            f"UPDATE books SET {', '.join(f'{field}=?' for field in TAXONOMY_FIELD_NAMES)} "
            "WHERE work_id = ?",
            tuple("" for _ in TAXONOMY_FIELD_NAMES) + (work_id,),
        )

    db.execute(
        "DELETE FROM work_taxonomy WHERE NOT EXISTS "
        "(SELECT 1 FROM books WHERE books.work_id = work_taxonomy.work_id)"
    )
    db.commit()
    db.close()


# ── Migration: Rename and extend contributor fields ─────────────────────
def migrate_add_contributor_fields() -> None:
    """Rename prologue_author and add the remaining contributor fields."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    cols = [r[1] for r in db.execute("PRAGMA table_info(books)").fetchall()]
    changed = False

    if "foreword_author" not in cols:
        if "prologue_author" in cols:
            db.execute("ALTER TABLE books RENAME COLUMN prologue_author TO foreword_author")
        else:
            db.execute("ALTER TABLE books ADD COLUMN foreword_author TEXT NOT NULL DEFAULT ''")
        changed = True
        cols = [r[1] for r in db.execute("PRAGMA table_info(books)").fetchall()]
    elif "prologue_author" in cols:
        db.execute("""
            UPDATE books
            SET foreword_author = prologue_author
            WHERE (foreword_author IS NULL OR foreword_author = '')
              AND prologue_author IS NOT NULL
              AND prologue_author != ''
        """)
        changed = True

    for column in ("epilogue_author", "contributing_author"):
        if column not in cols:
            db.execute(f"ALTER TABLE books ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            changed = True

    if changed:
        db.commit()
        print(">> Migration complete - contributor fields updated.")
    db.close()


# ── Migration: Normalize genre capitalization ───────────────────────────
def _title_case_genre(genre: str) -> str:
    """Capitalize a genre string using title case (each word capitalized)."""
    return " ".join(w.capitalize() for w in genre.strip().split())


def migrate_normalize_genres() -> None:
    """Normalize all genre values to title case."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row

    # Check if we've already run this (use a simple sentinel via PRAGMA)
    rows = db.execute("SELECT id, genre FROM books WHERE genre != ''").fetchall()
    any_changed = False
    for row in rows:
        old = row["genre"]
        parts = [_title_case_genre(p) for p in old.split(";")]
        new = "; ".join(parts)
        if old != new:
            db.execute("UPDATE books SET genre = ? WHERE id = ?", (new, row["id"]))
            any_changed = True
    if any_changed:
        print(">> Normalizing genre capitalization ...")
        db.commit()
        print(">> Genre capitalization normalized.")
    db.close()


# ── Migration: Merge genres into tags ────────────────────────────────────
def migrate_merge_genres_into_tags() -> None:
    """Move all genre values into the tags field and clear genre."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row

    # Only run if any book still has a non-empty genre
    rows = db.execute("SELECT id, genre, tags FROM books WHERE genre != ''").fetchall()
    if not rows:
        db.close()
        return

    print(">> Migrating: merging genres into tags ...")
    for row in rows:
        genre_val = row["genre"]
        tags_val = row["tags"] or ""
        # Collect unique values from both fields, preserving order
        seen: set[str] = set()
        merged: list[str] = []
        for part in genre_val.split(";"):
            part = part.strip()
            low = part.lower()
            if part and low not in seen:
                seen.add(low)
                merged.append(part)
        for part in tags_val.split(";"):
            part = part.strip()
            low = part.lower()
            if part and low not in seen:
                seen.add(low)
                merged.append(part)
        new_tags = "; ".join(merged)
        db.execute("UPDATE books SET tags = ?, genre = '' WHERE id = ?", (new_tags, row["id"]))
    db.commit()
    db.close()
    print(f">> Migration complete - genres merged into tags for {len(rows)} books.")


# ── Migration: Add annotation tables (quotes, annotations, words) ──────
def migrate_add_annotations() -> None:
    """Create quotes, annotations, and words tables."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    existing = {r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    if "quotes" in existing and "annotations" in existing and "words" in existing:
        db.close()
        return
    print(">> Migrating: adding annotation tables (quotes, annotations, words) ...")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS quotes (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            book_id TEXT    NOT NULL REFERENCES books(id) ON DELETE CASCADE,
            text    TEXT    NOT NULL DEFAULT '',
            page    INTEGER DEFAULT NULL
        );
        CREATE TABLE IF NOT EXISTS annotations (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            book_id TEXT    NOT NULL REFERENCES books(id) ON DELETE CASCADE,
            text    TEXT    NOT NULL DEFAULT '',
            page    INTEGER DEFAULT NULL,
            date    TEXT DEFAULT NULL
        );
        CREATE TABLE IF NOT EXISTS words (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            book_id    TEXT    NOT NULL REFERENCES books(id) ON DELETE CASCADE,
            word       TEXT    NOT NULL DEFAULT '',
            definition TEXT    NOT NULL DEFAULT '',
            synonyms   TEXT    NOT NULL DEFAULT '',
            translation TEXT   NOT NULL DEFAULT '',
            translation_language TEXT NOT NULL DEFAULT ''
        );
    """)
    db.commit()
    db.close()
    print(">> Migration complete — annotations tables created.")


def migrate_add_annotation_date() -> None:
    """Add an optional date to annotations."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    existing = {r[1] for r in db.execute("PRAGMA table_info(annotations)").fetchall()}
    if "date" not in existing:
        print(">> Migrating: adding date column to annotations ...")
        db.execute("ALTER TABLE annotations ADD COLUMN date TEXT DEFAULT NULL")
        db.commit()
    db.close()


def migrate_rename_legacy_annotation_table() -> None:
    """Rename the legacy annotation table and preserve its rows."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    existing = {r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    if "thoughts" not in existing:
        db.close()
        return
    print(">> Migrating: renaming legacy annotation table ...")
    if "annotations" not in existing:
        db.execute("ALTER TABLE thoughts RENAME TO annotations")
    else:
        db.execute(
            "INSERT INTO annotations (book_id, text, page) "
            "SELECT book_id, text, page FROM thoughts"
        )
        db.execute("DROP TABLE thoughts")
    db.commit()
    db.close()
    print(">> Migration complete — legacy annotation table renamed.")


def migrate_add_word_translations() -> None:
    """Add optional translation fields to words."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    cols = [r[1] for r in db.execute("PRAGMA table_info(words)").fetchall()]
    changed = False
    if "translation" not in cols:
        print(">> Migrating: adding translation column to words ...")
        db.execute("ALTER TABLE words ADD COLUMN translation TEXT NOT NULL DEFAULT ''")
        changed = True
    if "translation_language" not in cols:
        print(">> Migrating: adding translation_language column to words ...")
        db.execute("ALTER TABLE words ADD COLUMN translation_language TEXT NOT NULL DEFAULT ''")
        changed = True
    if changed:
        db.commit()
        print(">> Migration complete - translation fields added to words.")
    db.close()


def migrate_add_word_synonyms() -> None:
    """Add optional synonyms field to words."""
    if not DB_PATH.exists():
        return
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    cols = [r[1] for r in db.execute("PRAGMA table_info(words)").fetchall()]
    changed = False
    if "synonyms" not in cols:
        print(">> Migrating: adding synonyms column to words ...")
        db.execute("ALTER TABLE words ADD COLUMN synonyms TEXT NOT NULL DEFAULT ''")
        changed = True
    if changed:
        db.commit()
        print(">> Migration complete - synonyms field added to words.")
    db.close()


def migrate_externalize_images() -> None:
    """Extract cover/photo BLOBs from DB to filesystem files, then NULL the columns.

    Also backfills missing thumbnails from the extracted filesystem files.
    """
    if not DB_PATH.exists():
        return
    username = DB_PATH.stem
    db = sqlite3.connect(str(DB_PATH))

    # Check if any covers or photos still exist as BLOBs
    cover_count = db.execute(
        "SELECT COUNT(*) FROM books WHERE cover IS NOT NULL AND LENGTH(cover) > 0"
    ).fetchone()[0]
    photo_count = db.execute(
        "SELECT COUNT(*) FROM authors WHERE photo IS NOT NULL AND LENGTH(photo) > 0"
    ).fetchone()[0]
    # Check for missing thumbnails that need backfilling from filesystem
    missing_cover_thumbs = db.execute(
        "SELECT COUNT(*) FROM books WHERE has_cover = 1 AND cover_thumb IS NULL"
    ).fetchone()[0]
    missing_photo_thumbs = db.execute(
        "SELECT COUNT(*) FROM authors WHERE has_photo = 1 AND photo_thumb IS NULL"
    ).fetchone()[0]

    if cover_count == 0 and photo_count == 0 and missing_cover_thumbs == 0 and missing_photo_thumbs == 0:
        db.close()
        return  # already migrated

    need_vacuum = False

    # ── Phase 1: Extract BLOBs to filesystem ────────────────────────────
    if cover_count > 0 or photo_count > 0:
        print(f">> Migrating: externalizing images ({cover_count} covers, {photo_count} photos) ...")

        # Extract covers
        if cover_count > 0:
            covers_dir = IMAGES_DIR / username / "covers"
            covers_dir.mkdir(parents=True, exist_ok=True)
            rows = db.execute("SELECT id, cover FROM books WHERE cover IS NOT NULL AND LENGTH(cover) > 0").fetchall()
            for book_id, blob in rows:
                dest = covers_dir / f"{book_id}.webp"
                if not dest.exists():
                    dest.write_bytes(blob)
            db.execute("UPDATE books SET cover = NULL WHERE cover IS NOT NULL")
            db.commit()
            print(f"   Extracted {len(rows)} covers to {covers_dir}")
            need_vacuum = True

        # Extract author photos
        if photo_count > 0:
            authors_dir = IMAGES_DIR / username / "authors"
            authors_dir.mkdir(parents=True, exist_ok=True)
            rows = db.execute("SELECT name, photo FROM authors WHERE photo IS NOT NULL AND LENGTH(photo) > 0").fetchall()
            for name, blob in rows:
                slug = re.sub(r"[^a-z0-9]", "_", name.lower().strip())
                dest = authors_dir / f"{slug}.webp"
                if not dest.exists():
                    dest.write_bytes(blob)
            db.execute("UPDATE authors SET photo = NULL WHERE photo IS NOT NULL")
            db.commit()
            print(f"   Extracted {len(rows)} author photos to {authors_dir}")
            need_vacuum = True

    # ── Phase 2: Backfill missing thumbnails from filesystem files ──────
    if missing_cover_thumbs > 0:
        print(f">> Backfilling {missing_cover_thumbs} missing cover thumbnails ...")
        rows = db.execute("SELECT id FROM books WHERE has_cover = 1 AND cover_thumb IS NULL").fetchall()
        filled = 0
        for (book_id,) in rows:
            cover_file = IMAGES_DIR / username / "covers" / f"{book_id}.webp"
            if cover_file.exists():
                blob = cover_file.read_bytes()
                thumb = _generate_thumbnail(blob)
                if thumb:
                    db.execute("UPDATE books SET cover_thumb = ? WHERE id = ?", (thumb, book_id))
                    filled += 1
        db.commit()
        print(f"   Backfilled {filled}/{missing_cover_thumbs} cover thumbnails.")

    if missing_photo_thumbs > 0:
        print(f">> Backfilling {missing_photo_thumbs} missing author photo thumbnails ...")
        rows = db.execute("SELECT name FROM authors WHERE has_photo = 1 AND photo_thumb IS NULL").fetchall()
        filled = 0
        for (name,) in rows:
            slug = re.sub(r"[^a-z0-9]", "_", name.lower().strip())
            photo_file = IMAGES_DIR / username / "authors" / f"{slug}.webp"
            if photo_file.exists():
                blob = photo_file.read_bytes()
                thumb = _generate_thumbnail(blob)
                if thumb:
                    db.execute("UPDATE authors SET photo_thumb = ? WHERE name = ?", (thumb, name))
                    filled += 1
        db.commit()
        print(f"   Backfilled {filled}/{missing_photo_thumbs} author photo thumbnails.")

    # VACUUM to reclaim space after BLOB extraction
    if need_vacuum:
        print("   Running VACUUM to reclaim space ...")
        db.execute("VACUUM")

    db.close()
    print(">> Migration complete — images externalized.")


def migrate_add_performance_indexes() -> None:
    """Create secondary indexes for the most common stats and library queries."""
    if not DB_PATH.exists():
        return

    db = sqlite3.connect(str(DB_PATH))
    print(">> Migrating: adding performance indexes ...")
    db.executescript("""
        CREATE INDEX IF NOT EXISTS idx_books_library_status
            ON books(library_id, status);
        CREATE INDEX IF NOT EXISTS idx_books_work_primary
            ON books(work_id, is_primary_edition);
        CREATE INDEX IF NOT EXISTS idx_books_purchase_date
            ON books(purchase_date);
        CREATE INDEX IF NOT EXISTS idx_books_borrowed_start
            ON books(borrowed_start);
        CREATE INDEX IF NOT EXISTS idx_books_source_type
            ON books(source_type);

        CREATE INDEX IF NOT EXISTS idx_readings_book_number
            ON readings(book_id, reading_number);
        CREATE INDEX IF NOT EXISTS idx_readings_status_book
            ON readings(status, book_id);

        CREATE INDEX IF NOT EXISTS idx_sessions_book_date
            ON sessions(book_id, date);
        CREATE INDEX IF NOT EXISTS idx_sessions_reading_date
            ON sessions(reading_id, date);

        CREATE INDEX IF NOT EXISTS idx_periods_book_range
            ON periods(book_id, start_date, end_date);
        CREATE INDEX IF NOT EXISTS idx_periods_reading_range
            ON periods(reading_id, start_date, end_date);

        CREATE INDEX IF NOT EXISTS idx_ratings_book_id
            ON ratings(book_id);

        CREATE INDEX IF NOT EXISTS idx_book_series_series_book
            ON book_series(series_id, book_id);

        CREATE INDEX IF NOT EXISTS idx_books_library_has_cover
            ON books(library_id, has_cover);

        CREATE INDEX IF NOT EXISTS idx_readings_book_status
            ON readings(book_id, status);
    """)
    db.commit()
    db.close()
    print(">> Migration complete — performance indexes added.")


def migrate_remove_source_short_name() -> None:
    """Drop the legacy short_name column from sources."""
    if not DB_PATH.exists():
        return

    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=OFF")

    cols = [r[1] for r in db.execute("PRAGMA table_info(sources)").fetchall()]
    if "short_name" not in cols:
        db.close()
        return

    print(">> Migrating: removing legacy source short names ...")
    all_sources = db.execute("SELECT * FROM sources ORDER BY name").fetchall()

    db.execute("DROP TABLE IF EXISTS sources")
    db.execute("""
        CREATE TABLE sources (
            id                      TEXT    PRIMARY KEY,
            type                    TEXT    NOT NULL DEFAULT '',
            name                    TEXT    NOT NULL DEFAULT '',
            location                TEXT    NOT NULL DEFAULT '',
            address                 TEXT    NOT NULL DEFAULT '',
            latitude                TEXT    NOT NULL DEFAULT '',
            longitude               TEXT    NOT NULL DEFAULT '',
            is_permanently_closed   INTEGER NOT NULL DEFAULT 0,
            url                     TEXT    NOT NULL DEFAULT '',
            notes                   TEXT    NOT NULL DEFAULT ''
        )
    """)

    for row in all_sources:
        source = dict(row)
        name = (source.get("name") or "").strip() or (source.get("short_name") or "").strip()
        db.execute(
            "INSERT INTO sources (id, type, name, location, address, latitude, longitude, is_permanently_closed, url, notes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                source["id"],
                source.get("type", ""),
                name,
                source.get("location", ""),
                source.get("address", ""),
                source.get("latitude", ""),
                source.get("longitude", ""),
                1 if source.get("is_permanently_closed") else 0,
                source.get("url", ""),
                source.get("notes", ""),
            ),
        )

    db.commit()
    db.close()
    print(">> Migration complete — sources now use a single name field.")


def migrate_add_source_place_details() -> None:
    """Add structured place metadata to sources."""
    if not DB_PATH.exists():
        return

    db = sqlite3.connect(str(DB_PATH))
    cols = [r[1] for r in db.execute("PRAGMA table_info(sources)").fetchall()]
    changed = False

    if "address" not in cols:
        db.execute("ALTER TABLE sources ADD COLUMN address TEXT NOT NULL DEFAULT ''")
        changed = True
    if "latitude" not in cols:
        db.execute("ALTER TABLE sources ADD COLUMN latitude TEXT NOT NULL DEFAULT ''")
        changed = True
    if "longitude" not in cols:
        db.execute("ALTER TABLE sources ADD COLUMN longitude TEXT NOT NULL DEFAULT ''")
        changed = True
    if "is_permanently_closed" not in cols:
        db.execute("ALTER TABLE sources ADD COLUMN is_permanently_closed INTEGER NOT NULL DEFAULT 0")
        changed = True

    if changed:
        db.commit()
        print(">> Migration complete — sources now include place metadata.")

    db.close()


def migrate_add_source_event_dates() -> None:
    """Add the date range fields used by event sources."""
    if not DB_PATH.exists():
        return

    db = sqlite3.connect(str(DB_PATH))
    cols = [r[1] for r in db.execute("PRAGMA table_info(sources)").fetchall()]
    changed = False

    if "start_date" not in cols:
        db.execute("ALTER TABLE sources ADD COLUMN start_date TEXT NOT NULL DEFAULT ''")
        changed = True
    if "end_date" not in cols:
        db.execute("ALTER TABLE sources ADD COLUMN end_date TEXT NOT NULL DEFAULT ''")
        changed = True

    if changed:
        db.commit()
        print(">> Migration complete — sources now include event dates.")

    db.close()


def migrate_add_expected_finish_date() -> None:
    """Add the per-book expected finish date used by reading plans."""
    if not DB_PATH.exists():
        return

    db = sqlite3.connect(str(DB_PATH))
    cols = [r[1] for r in db.execute("PRAGMA table_info(books)").fetchall()]
    if "expected_finish_date" not in cols:
        db.execute("ALTER TABLE books ADD COLUMN expected_finish_date TEXT NOT NULL DEFAULT ''")
        db.commit()
        print(">> Migration complete — books now support expected finish dates.")
    db.close()


def migrate_add_finish_plan_mode() -> None:
    """Add and normalize the per-book finish plan cadence."""
    if not DB_PATH.exists():
        return

    db = sqlite3.connect(str(DB_PATH))
    cols = [r[1] for r in db.execute("PRAGMA table_info(books)").fetchall()]
    changed = False
    if "finish_plan_mode" not in cols:
        db.execute("ALTER TABLE books ADD COLUMN finish_plan_mode TEXT NOT NULL DEFAULT 'daily'")
        changed = True

    result = db.execute(
        "UPDATE books SET finish_plan_mode = ? "
        "WHERE finish_plan_mode IS NULL OR finish_plan_mode NOT IN (?, ?)",
        (FINISH_PLAN_MODE_DAILY,) + FINISH_PLAN_MODES,
    )
    if result.rowcount:
        changed = True

    if changed:
        db.commit()
        print(">> Migration complete — books now support Daily and Weekly finish plans.")
    db.close()


def migrate_add_characters() -> None:
    """Add book-scoped character annotations."""
    if not DB_PATH.exists():
        return

    db = sqlite3.connect(str(DB_PATH))
    existing = db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name = 'characters'"
    ).fetchone()
    if existing:
        db.close()
        return

    db.execute("""
        CREATE TABLE characters (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            book_id     TEXT    NOT NULL REFERENCES books(id) ON DELETE CASCADE,
            name        TEXT    NOT NULL DEFAULT '',
            description TEXT    NOT NULL DEFAULT '',
            biography   TEXT    NOT NULL DEFAULT ''
        )
    """)
    db.commit()
    db.close()
    print(">> Migration complete - character annotations table created.")


def migrate_add_character_order() -> None:
    """Add and backfill the manual display order for character annotations."""
    if not DB_PATH.exists():
        return

    db = sqlite3.connect(str(DB_PATH))
    cols = [r[1] for r in db.execute("PRAGMA table_info(characters)").fetchall()]
    if "display_order" not in cols:
        db.execute("ALTER TABLE characters ADD COLUMN display_order INTEGER NOT NULL DEFAULT 0")
        rows = db.execute(
            "SELECT id, book_id FROM characters ORDER BY book_id, name COLLATE NOCASE, id"
        ).fetchall()
        next_orders: dict[str, int] = {}
        for character_id, book_id in rows:
            display_order = next_orders.get(book_id, 0)
            db.execute(
                "UPDATE characters SET display_order = ? WHERE id = ?",
                (display_order, character_id),
            )
            next_orders[book_id] = display_order + 1
        db.commit()
        print(">> Migration complete - character display order added.")
    db.close()


def migrate_add_character_metadata() -> None:
    if not DB_PATH.exists():
        return

    db = sqlite3.connect(str(DB_PATH))
    cols = [row[1] for row in db.execute("PRAGMA table_info(characters)").fetchall()]
    if "importance" not in cols:
        db.execute(
            "ALTER TABLE characters ADD COLUMN importance TEXT NOT NULL DEFAULT 'Supporting'"
        )
    if "roles" not in cols:
        db.execute(
            "ALTER TABLE characters ADD COLUMN roles TEXT NOT NULL DEFAULT '[\"Other\"]'"
        )
    db.commit()
    db.close()


def migrate_add_character_portrait() -> None:
    """Add file-backed character portrait metadata and thumbnails."""
    if not DB_PATH.exists():
        return

    db = sqlite3.connect(str(DB_PATH))
    cols = [row[1] for row in db.execute("PRAGMA table_info(characters)").fetchall()]
    if "has_portrait" not in cols:
        db.execute(
            "ALTER TABLE characters ADD COLUMN has_portrait INTEGER NOT NULL DEFAULT 0"
        )
    if "portrait_hash" not in cols:
        db.execute(
            "ALTER TABLE characters ADD COLUMN portrait_hash TEXT NOT NULL DEFAULT ''"
        )
    if "portrait_thumb" not in cols:
        db.execute(
            "ALTER TABLE characters ADD COLUMN portrait_thumb BLOB DEFAULT NULL"
        )
    db.commit()
    db.close()


def migrate_add_character_portrait_gallery() -> None:
    """Create the portrait gallery and preserve existing character image paths."""
    if not DB_PATH.exists():
        return

    db = sqlite3.connect(str(DB_PATH))
    db.execute("PRAGMA foreign_keys=OFF")
    db.execute("""
        CREATE TABLE IF NOT EXISTS character_portraits (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            character_id   INTEGER NOT NULL REFERENCES characters(id) ON DELETE CASCADE,
            display_order  INTEGER NOT NULL DEFAULT 0,
            caption        TEXT    NOT NULL DEFAULT '',
            is_primary     INTEGER NOT NULL DEFAULT 0,
            portrait_hash  TEXT    NOT NULL DEFAULT '',
            portrait_thumb BLOB    DEFAULT NULL
        )
    """)
    # Reuse character IDs for legacy primary portraits so their files keep the same paths.
    db.execute(
        "INSERT OR IGNORE INTO character_portraits "
        "(id, character_id, display_order, caption, is_primary, portrait_hash, portrait_thumb) "
        "SELECT id, id, 0, '', 1, portrait_hash, portrait_thumb "
        "FROM characters WHERE has_portrait = 1"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_character_portraits_order "
        "ON character_portraits(character_id, display_order, id)"
    )
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_character_portraits_primary "
        "ON character_portraits(character_id) WHERE is_primary = 1"
    )
    db.commit()
    db.close()


def migrate_add_character_deceased() -> None:
    """Add the deceased marker to character annotations."""
    if not DB_PATH.exists():
        return

    db = sqlite3.connect(str(DB_PATH))
    cols = [row[1] for row in db.execute("PRAGMA table_info(characters)").fetchall()]
    if "deceased" not in cols:
        db.execute(
            "ALTER TABLE characters ADD COLUMN deceased INTEGER NOT NULL DEFAULT 0"
        )
        db.commit()
    db.close()


# ── Migration: Add book chapters ─────────────────────────────────────────
def migrate_add_chapters() -> None:
    """Create the table used to store book chapter ranges."""
    if not DB_PATH.exists():
        return

    db = sqlite3.connect(str(DB_PATH))
    exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'chapters'"
    ).fetchone()
    if not exists:
        print(">> Migrating: adding book chapters...")
        db.execute("""
            CREATE TABLE chapters (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                book_id      TEXT    NOT NULL REFERENCES books(id) ON DELETE CASCADE,
                name         TEXT    NOT NULL DEFAULT '',
                start_page   INTEGER NOT NULL,
                end_page     INTEGER NOT NULL,
                is_skippable INTEGER NOT NULL DEFAULT 0 CHECK(is_skippable IN (0, 1)),
                CHECK(start_page >= 1),
                CHECK(end_page >= start_page)
            )
        """)
        db.commit()
        print(">> Migration complete — books now support chapters.")
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_chapters_book_page "
        "ON chapters(book_id, start_page, end_page, id)"
    )
    db.commit()
    db.close()


# ── Cover colour helper ─────────────────────────────────────────────────
THUMB_MAX_WIDTH = 300


def _generate_thumbnail(cover_blob: bytes | None) -> bytes | None:
    """Resize a cover image to a JPEG thumbnail (max 300 px wide)."""
    if not cover_blob:
        return None
    try:
        img = Image.open(io.BytesIO(cover_blob)).convert("RGB")
        if img.width <= THUMB_MAX_WIDTH:
            return cover_blob  # already small enough
        ratio = THUMB_MAX_WIDTH / img.width
        new_h = int(img.height * ratio)
        img = img.resize((THUMB_MAX_WIDTH, new_h), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=80)
        return buf.getvalue()
    except Exception:
        return None


def _extract_cover_palette(cover_blob: bytes | None, n: int = 10) -> list[str]:
    """Return up to *n* diverse dominant colours from a cover image.

    1.  Quantise the image to find candidate colours, filtering out
        near-black / near-white by luminance.
    2.  Seed the palette with the single most frequent candidate.
    3.  Iteratively pick the candidate that maximises its minimum
        Euclidean distance (in RGB space) to every colour already in
        the palette.  This ensures visual diversity.
    """
    if not cover_blob:
        return []
    try:
        img = Image.open(io.BytesIO(cover_blob)).convert("RGB")
        img = img.resize((50, 50), Image.LANCZOS)
        pixels = list(img.get_flattened_data() if hasattr(img, "get_flattened_data") else img.getdata())
        quantised = [((r >> 4) << 4, (g >> 4) << 4, (b >> 4) << 4) for r, g, b in pixels]
        if not quantised:
            return ["#888888"]

        # Build candidate list (unique colours, luminance-filtered)
        ranking = Counter(quantised).most_common()
        candidates: list[tuple[int, int, int]] = []
        seen: set[tuple[int, int, int]] = set()
        for color, _count in ranking:
            if color in seen:
                continue
            seen.add(color)
            r, g, b = color
            luminance = 0.299 * r + 0.587 * g + 0.114 * b
            if luminance < 55 or luminance > 210:
                continue
            candidates.append(color)

        if not candidates:
            # All colours too dark/light – just use the most common
            return ["#{:02x}{:02x}{:02x}".format(*ranking[0][0])]

        # Greedy farthest-point sampling for diversity
        palette_rgb: list[tuple[int, int, int]] = [candidates[0]]
        remaining = set(range(1, len(candidates)))

        while len(palette_rgb) < n and remaining:
            best_idx = -1
            best_dist = -1.0
            for idx in remaining:
                c = candidates[idx]
                # Minimum distance to any colour already chosen
                min_d = min(
                    (c[0] - p[0]) ** 2 + (c[1] - p[1]) ** 2 + (c[2] - p[2]) ** 2
                    for p in palette_rgb
                )
                if min_d > best_dist:
                    best_dist = min_d
                    best_idx = idx
            if best_idx < 0:
                break
            palette_rgb.append(candidates[best_idx])
            remaining.discard(best_idx)

        return ["#{:02x}{:02x}{:02x}".format(*c) for c in palette_rgb]
    except Exception:
        return ["#888888"]


def _extract_dominant_color(cover_blob: bytes | None) -> str:
    """Return the best dominant colour of a cover image as '#RRGGBB'."""
    palette = _extract_cover_palette(cover_blob, n=1)
    return palette[0] if palette else "#888888"


# ── Database helpers ─────────────────────────────────────────────────────
def get_db() -> sqlite3.Connection:
    """Return a per-request database connection (cached on ``g``)."""
    if "db" not in g:
        # Determine the DB path for the current user
        current_user = _get_valid_current_user()
        if current_user:
            db_path = _get_user_db_path(current_user)
        else:
            db_path = DB_PATH
        g.db = sqlite3.connect(str(db_path))
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA journal_mode=WAL")
        g.db.execute("PRAGMA foreign_keys=ON")
    return g.db


@app.teardown_appcontext
def close_db(exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


# ── Library helpers ──────────────────────────────────────────────────────
def _get_selected_library_ids() -> list[int]:
    """Return selected library IDs from cookie (comma-separated).

    An empty list means *all* libraries are selected (no filter).
    Backward-compatible: old cookie value ``"0"`` (All) is treated as
    empty; a single numeric value ``"3"`` becomes ``[3]``.
    """
    raw = request.cookies.get("librarium_library", "")
    if not raw:
        return []
    db = get_db()
    all_ids = {r["id"] for r in db.execute("SELECT id FROM libraries").fetchall()}
    selected: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        try:
            lid = int(part)
            if lid in all_ids:
                selected.append(lid)
        except (ValueError, TypeError):
            pass
    return selected


def _get_similar_works_fields() -> tuple[str, ...]:
    """Return taxonomy fields enabled for Similar Works comparisons."""
    raw = request.cookies.get("librarium_similar_fields")
    if raw is None:
        return TAXONOMY_FIELD_NAMES
    selected = {part.strip() for part in raw.split(",")}
    return tuple(field for field in TAXONOMY_FIELD_NAMES if field in selected)


def _lib_filter(lib_ids: list[int], col: str = "library_id") -> tuple[str, tuple]:
    """Return (sql_condition, params) for library filtering.

    An empty *lib_ids* list means no filtering (all libraries).
    """
    if not lib_ids:
        return ("1=1", ())
    if len(lib_ids) == 1:
        return (f"{col} = ?", (lib_ids[0],))
    placeholders = ",".join("?" * len(lib_ids))
    return (f"{col} IN ({placeholders})", tuple(lib_ids))


def _split_book_authors(raw_author: str) -> list[str]:
    """Return the individual author names stored in a book row."""
    authors = [a.strip() for a in (raw_author or "").split(";") if a.strip()]
    return authors or ["Unknown"]


def _parse_pen_name_list(raw_value: str) -> list[str]:
    """Parse a semicolon/newline separated pen-name list from a form field."""
    names: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[;\r\n]+", raw_value or ""):
        name = part.strip()
        if not name:
            continue
        lowered = name.casefold()
        if lowered in seen:
            continue
        seen.add(lowered)
        names.append(name)
    return names


def _get_author_canonical_map(db: sqlite3.Connection | None = None) -> dict[str, str]:
    """Return {author_name: canonical_author_name} for pen-name redirects."""
    cached = getattr(g, "_author_canonical_map", None)
    if cached is not None:
        return cached

    if db is None:
        db = get_db()

    try:
        mapping = {
            row["name"]: (row["canonical_author"] or "").strip()
            for row in db.execute("SELECT name, canonical_author FROM authors").fetchall()
            if (row["canonical_author"] or "").strip()
        }
    except sqlite3.Error:
        mapping = {}

    g._author_canonical_map = mapping
    return mapping


def _resolve_author_page_name(author_name: str, canonical_map: dict[str, str] | None = None) -> str:
    """Resolve an author or pen name to the canonical author page name."""
    current = (author_name or "").strip() or "Unknown"
    if canonical_map is None:
        canonical_map = _get_author_canonical_map()

    seen: set[str] = set()
    while True:
        target = (canonical_map.get(current) or "").strip()
        if not target or target == current or target in seen:
            return current
        seen.add(current)
        current = target


def _get_author_pen_names(author_name: str, canonical_map: dict[str, str] | None = None) -> list[str]:
    """Return all pen names that resolve to the given canonical author."""
    if canonical_map is None:
        canonical_map = _get_author_canonical_map()
    pen_names = [
        name for name in canonical_map
        if name != author_name and _resolve_author_page_name(name, canonical_map) == author_name
    ]
    pen_names.sort(key=str.lower)
    return pen_names


@app.context_processor
def inject_library_context():
    """Make shared library and Similar Works settings available to templates."""
    try:
        db = get_db()
        lib_ids = _get_selected_library_ids()
        all_libs = db.execute(
            "SELECT * FROM libraries ORDER BY id"
        ).fetchall()
        all_lib_dicts = [dict(l) for l in all_libs]
        all_lib_ids = [l["id"] for l in all_libs]
        # When nothing is explicitly selected, all libraries are active
        sel_ids = lib_ids if lib_ids else all_lib_ids
        author_canonical_map = _get_author_canonical_map(db)

        def author_page_name(author_name: str) -> str:
            return _resolve_author_page_name(author_name, author_canonical_map)

        current_user = _get_valid_current_user()
        backup_dir = str(_get_user_backup_dir(current_user)) if current_user else str(BACKUP_DIR)
        return {
            "selected_library_ids": sel_ids,
            "all_libraries": all_lib_dicts,
            "taxonomy_fields": TAXONOMY_FIELDS,
            "similar_works_fields": _get_similar_works_fields(),
            "app_version": APP_VERSION,
            "current_user": current_user,
            "backup_dir": backup_dir,
            "db_path": str(DB_PATH),
            "author_page_name": author_page_name,
        }
    except Exception:
        def author_page_name(author_name: str) -> str:
            return author_name

        return {
            "selected_library_ids": [],
            "all_libraries": [],
            "taxonomy_fields": TAXONOMY_FIELDS,
            "similar_works_fields": TAXONOMY_FIELD_NAMES,
            "app_version": APP_VERSION,
            "current_user": _get_valid_current_user() if request else "",
            "backup_dir": str(BACKUP_DIR),
            "db_path": str(DB_PATH),
            "author_page_name": author_page_name,
        }


@app.context_processor
def inject_navigation_context():
    """Make the current session's previous page available to the shared layout."""
    navigation_back = getattr(g, "_navigation_back", None)
    if navigation_back:
        navigation_back = dict(navigation_back)
        navigation_back["href"] = url_for("navigation_back")
    else:
        navigation_back = _navigation_fallback()
        if navigation_back:
            navigation_back["href"] = navigation_back["url"]
    return {"navigation_back": navigation_back}


# ── Rating dimensions ────────────────────────────────────────────────────
RATING_DIMENSIONS = [
    {
        "group": "Emotional Impact",
        "items": [
            {"key": "heartfelt",  "label": "Heartfelt",  "tip": "Emotional depth, emotional connection"},
            {"key": "tear",       "label": "Tear",       "tip": "Emotional impact, tear-jerking moments"},
            {"key": "inspiring",  "label": "Inspiring",  "tip": "Motivational, uplifting"},
            {"key": "melancholy", "label": "Melancholy", "tip": "Sadness, dark emotions"},
            {"key": "nostalgia",  "label": "Nostalgia",  "tip": "Bittersweet, reminiscent feelings"},
            {"key": "cathartic",  "label": "Cathartic",  "tip": "Cleansing, emotionally releasing"},
        ],
    },
    {
        "group": "Story & Plot",
        "items": [
            {"key": "plot_quality",  "label": "Plot Quality",  "tip": "Narrative strength, coherence"},
            {"key": "ending_satisfaction", "label": "Ending Satisfaction", "tip": "How satisfying, fitting, earned, and effective the conclusion is"},
            {"key": "predictability","label": "Predictability","tip": "How surprising / unpredictable"},
            {"key": "pacing",        "label": "Pacing",        "tip": "Flow, speed of story progression"},
            {"key": "plot_twists",   "label": "Plot Twists",   "tip": "Unexpected turns and surprises"},
            {"key": "worldbuilding", "label": "Worldbuilding", "tip": "Immersive setting construction"},
            {"key": "character_arc", "label": "Character Arc", "tip": "Character growth and development"},
        ],
    },
    {
        "group": "Writing & Style",
        "items": [
            {"key": "writing_quality","label": "Writing Quality","tip": "Prose, descriptions, language"},
            {"key": "vocabulary_gain","label": "Vocabulary Gain","tip": "How many new words/expressions you learned"},
            {"key": "dialogue",      "label": "Dialogue",      "tip": "Quality and naturalness of conversations"},
            {"key": "voice",         "label": "Voice",         "tip": "Author's distinct narrative voice"},
            {"key": "symbolism",     "label": "Symbolism",     "tip": "Deeper meanings, literary depth"},
            {"key": "editorial_quality","label": "Editorial Quality","tip": "Grammar/orthography errors; textual cleanliness"},
        ],
    },
    {
        "group": "Genre-Specific",
        "items": [
            {"key": "suspense", "label": "Suspense", "tip": "Tension, mystery"},
            {"key": "thrill",   "label": "Thrill",   "tip": "Action, excitement, adrenaline"},
            {"key": "humor",    "label": "Humor",    "tip": "Comedy, wit, funny moments"},
            {"key": "romance",  "label": "Romance",  "tip": "Romantic elements and chemistry"},
            {"key": "mystery",  "label": "Mystery",  "tip": "Engaging puzzle / mystery elements"},
            {"key": "horror",   "label": "Horror",   "tip": "Fear, dread, scary elements"},
        ],
    },
    {
        "group": "Engagement",
        "items": [
            {"key": "addiction",    "label": "Addiction",    "tip": "Page-turner, couldn't put it down"},
            {"key": "afterglow",     "label": "Afterglow",     "tip": "How long it lingered in your mind after reading"},
            {"key": "rereadability","label": "Rereadability","tip": "Worth reading again"},
            {"key": "originality",  "label": "Originality",  "tip": "Uniqueness, freshness"},
        ],
    },
    {
        "group": "Intellectual",
        "items": [
            {"key": "thought_provoking",      "label": "Thought-Provoking",      "tip": "Philosophical, makes you think"},
            {"key": "complexity",              "label": "Complexity",              "tip": "Intellectual challenge"},
            {"key": "historical_cultural_value","label": "Historical / Cultural Value","tip": "Educational content"},
            {"key": "argumentation",  "label": "Argumentation",  "tip": "Strength of arguments and reasoning"},
            {"key": "clarity",        "label": "Clarity",        "tip": "How well complex ideas are explained"},
        ],
    },
    {
        "group": "Non-Fiction",
        "items": [
            {"key": "research_depth", "label": "Research Depth", "tip": "Thoroughness of the author's research"},
            {"key": "accuracy",       "label": "Accuracy",       "tip": "Factual correctness and reliability"},
            {"key": "evidence",       "label": "Evidence",       "tip": "Quality of supporting data, sources, citations"},
            {"key": "practicality",   "label": "Practicality",   "tip": "Actionable takeaways, real-world applicability"},
            {"key": "objectivity",    "label": "Objectivity",    "tip": "Balanced perspective, fairness"},
            {"key": "relevance",      "label": "Relevance",      "tip": "Timeliness and current applicability"},
        ],
    },
    {
        "group": "Visual Art",
        "items": [
            {"key": "art_quality",        "label": "Art Quality",        "tip": "Overall quality of illustrations, line work, and artistic style"},
            {"key": "character_design",    "label": "Character Design",   "tip": "Visual distinctiveness and memorability of characters"},
            {"key": "color_inking",        "label": "Color & Inking",     "tip": "Quality of coloring palette or black-and-white inking"},
            {"key": "background_art",      "label": "Background Art",     "tip": "Detail, atmosphere, and richness of environments"},
            {"key": "cover_art",           "label": "Cover Art",          "tip": "Visual impact and appeal of cover illustrations"},
            {"key": "visual_consistency",  "label": "Visual Consistency", "tip": "Art quality maintained across chapters and volumes"},
        ],
    },
    {
        "group": "Sequential Narrative",
        "items": [
            {"key": "panel_layout",          "label": "Panel Layout",          "tip": "Page composition, panel flow, and reading rhythm"},
            {"key": "visual_storytelling",   "label": "Visual Storytelling",   "tip": "How effectively the art drives the narrative without words"},
            {"key": "action_choreography",   "label": "Action Choreography",   "tip": "Dynamic movement, impact, and clarity in action scenes"},
            {"key": "expressiveness",        "label": "Expressiveness",        "tip": "Emotional range conveyed through faces and body language"},
            {"key": "text_integration",      "label": "Text Integration",      "tip": "Harmony of speech bubbles, sound effects, and narration with art"},
            {"key": "splash_pages",          "label": "Splash Pages",          "tip": "Storytelling impact of full-page and double-page spreads"},
        ],
    },
]


def _get_current_reading_id(db, book_id: str) -> int:
    """Return the latest reading ID for a book, creating one if needed."""
    row = db.execute(
        "SELECT id FROM readings WHERE book_id = ? ORDER BY reading_number DESC LIMIT 1",
        (book_id,),
    ).fetchone()
    if row:
        return row["id"]
    # Auto-create reading #1
    book = db.execute("SELECT status FROM books WHERE id = ?", (book_id,)).fetchone()
    status = book["status"] if book else "reading"
    db.execute(
        "INSERT INTO readings (book_id, reading_number, status) VALUES (?, 1, ?)",
        (book_id, status),
    )
    db.commit()
    return db.execute("SELECT last_insert_rowid()").fetchone()[0]


def _load_ratings(book_id: str) -> dict:
    """Load ratings for a book from the database."""
    db = get_db()
    rows = db.execute(
        "SELECT dimension_key, value FROM ratings WHERE book_id = ?", (book_id,)
    ).fetchall()
    return {r["dimension_key"]: r["value"] for r in rows}


def _save_ratings(book_id: str, ratings: dict) -> None:
    """Save ratings for a book (replace all)."""
    db = get_db()
    db.execute("DELETE FROM ratings WHERE book_id = ?", (book_id,))
    for key, val in ratings.items():
        if isinstance(val, (int, float)) and val > 0:
            db.execute(
                "INSERT INTO ratings (book_id, dimension_key, value) VALUES (?,?,?)",
                (book_id, key, int(val)),
            )
    db.commit()


def _calc_avg_rating(ratings: dict) -> float | None:
    """Return the grouped average: average of each non-empty group's average."""
    group_avgs = []
    for group in RATING_DIMENSIONS:
        values = [
            ratings[item["key"]]
            for item in group["items"]
            if isinstance(ratings.get(item["key"]), (int, float)) and ratings[item["key"]] > 0
        ]
        if values:
            group_avgs.append(sum(values) / len(values))
    if not group_avgs:
        return None
    avg = sum(group_avgs) / len(group_avgs)
    return math.floor(avg * 100 + 0.5) / 100  # round half-up (matches JS)


def _load_avg_ratings_for_books(db, book_ids: list[str]) -> dict[str, float | None]:
    """Load grouped average ratings for many books in a single query."""
    unique_book_ids = list(dict.fromkeys(book_ids))
    if not unique_book_ids:
        return {}

    placeholders = ",".join("?" * len(unique_book_ids))
    ratings_by_book: dict[str, dict[str, int]] = {bid: {} for bid in unique_book_ids}
    for row in db.execute(
        f"SELECT book_id, dimension_key, value FROM ratings WHERE book_id IN ({placeholders})",
        unique_book_ids,
    ).fetchall():
        ratings_by_book.setdefault(row["book_id"], {})[row["dimension_key"]] = row["value"]

    return {
        bid: _calc_avg_rating(ratings_by_book.get(bid, {}))
        for bid in unique_book_ids
    }


def _load_edition_counts_for_work_ids(db, work_ids: list[str]) -> dict[str, int]:
    """Return edition counts keyed by work_id."""
    unique_work_ids = [wid for wid in dict.fromkeys(work_ids) if wid]
    if not unique_work_ids:
        return {}

    placeholders = ",".join("?" * len(unique_work_ids))
    return {
        row["work_id"]: row["c"]
        for row in db.execute(
            f"SELECT work_id, COUNT(*) AS c FROM books WHERE work_id IN ({placeholders}) GROUP BY work_id",
            unique_work_ids,
        ).fetchall()
    }


def _load_reading_bounds(db, reading_ids: list[int]) -> dict[int, dict[str, str | None]]:
    """Return first/last activity dates keyed by reading_id."""
    unique_reading_ids = [rid for rid in dict.fromkeys(reading_ids) if rid is not None]
    if not unique_reading_ids:
        return {}

    placeholders = ",".join("?" * len(unique_reading_ids))
    bounds: dict[int, dict[str, str | None]] = {
        rid: {"start": None, "end": None}
        for rid in unique_reading_ids
    }

    def _merge_bounds(reading_id: int, start_value: str | None, end_value: str | None) -> None:
        entry = bounds.setdefault(reading_id, {"start": None, "end": None})
        if start_value and (entry["start"] is None or start_value < entry["start"]):
            entry["start"] = start_value
        if end_value and (entry["end"] is None or end_value > entry["end"]):
            entry["end"] = end_value

    for row in db.execute(
        f"SELECT reading_id, MIN(date) AS start_date, MAX(date) AS end_date "
        f"FROM sessions WHERE reading_id IN ({placeholders}) AND date != '' GROUP BY reading_id",
        unique_reading_ids,
    ).fetchall():
        _merge_bounds(row["reading_id"], row["start_date"], row["end_date"])

    for row in db.execute(
        f"SELECT reading_id, MIN(start_date) AS start_date, "
        f"MAX(CASE WHEN end_date != '' THEN end_date ELSE start_date END) AS end_date "
        f"FROM periods WHERE reading_id IN ({placeholders}) AND start_date != '' GROUP BY reading_id",
        unique_reading_ids,
    ).fetchall():
        _merge_bounds(row["reading_id"], row["start_date"], row["end_date"])

    return bounds


def _load_book_session_totals(db, lf_b: str, lp_b: tuple) -> dict[str, dict[str, int]]:
    """Return total tracked session pages/time keyed by book_id."""
    return {
        row["book_id"]: {
            "pages": row["pages"] or 0,
            "seconds": row["seconds"] or 0,
        }
        for row in db.execute(
            "SELECT s.book_id, COALESCE(SUM(s.pages), 0) AS pages, "
            "COALESCE(SUM(s.duration_seconds), 0) AS seconds "
            "FROM sessions s JOIN books b ON b.id = s.book_id "
            f"WHERE {lf_b} GROUP BY s.book_id",
            lp_b,
        ).fetchall()
    }


def _estimate_period_seconds(
    *,
    period_pages: int = 0,
    explicit_period_seconds: int = 0,
    is_pct_format: bool = False,
    session_pages: int = 0,
    session_seconds: int = 0,
    fallback_pages: int = 0,
    fallback_seconds: int = 0,
) -> int:
    """Resolve total period time, preferring stored duration and falling back to page ratios."""
    explicit_period_seconds = int(explicit_period_seconds or 0)
    if is_pct_format:
        return explicit_period_seconds
    if explicit_period_seconds > 0:
        return explicit_period_seconds

    period_pages = int(period_pages or 0)
    if period_pages <= 0:
        return 0

    for pages, seconds in (
        (int(session_pages or 0), int(session_seconds or 0)),
        (int(fallback_pages or 0), int(fallback_seconds or 0)),
    ):
        if pages > 0 and seconds > 0:
            return int(period_pages * (seconds / pages))
    return 0


def _resolve_date_span(start_raw: str | None, end_raw: str | None) -> tuple[date, date] | tuple[None, None]:
    """Parse and normalize a date span."""
    start_value = (start_raw or end_raw or "").strip()
    end_value = (end_raw or start_raw or "").strip()
    if not start_value or not end_value:
        return None, None

    try:
        start_day = date.fromisoformat(start_value)
        end_day = date.fromisoformat(end_value)
    except (TypeError, ValueError):
        return None, None

    if end_day < start_day:
        start_day, end_day = end_day, start_day
    return start_day, end_day


def _iter_date_span(
    start_raw: str | None,
    end_raw: str | None,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
):
    """Yield every ISO day covered by a date span, optionally clipped to a range."""
    start_day, end_day = _resolve_date_span(start_raw, end_raw)
    if not start_day or not end_day:
        return

    if date_from:
        try:
            start_day = max(start_day, date.fromisoformat(date_from))
        except ValueError:
            pass
    if date_to:
        try:
            end_day = min(end_day, date.fromisoformat(date_to))
        except ValueError:
            pass
    if end_day < start_day:
        return

    current = start_day
    while current <= end_day:
        yield current.isoformat()
        current += timedelta(days=1)


def _iter_date_span_with_offset(
    start_raw: str | None,
    end_raw: str | None,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
):
    """Yield tuples of (ISO day, offset from start_day) covered by a date span."""
    start_day, end_day = _resolve_date_span(start_raw, end_raw)
    if not start_day or not end_day:
        return

    orig_start = start_day
    if date_from:
        try:
            start_day = max(start_day, date.fromisoformat(date_from))
        except ValueError:
            pass
    if date_to:
        try:
            end_day = min(end_day, date.fromisoformat(date_to))
        except ValueError:
            pass
    if end_day < start_day:
        return

    current = start_day
    offset = (current - orig_start).days
    while current <= end_day:
        yield current.isoformat(), offset
        current += timedelta(days=1)
        offset += 1


def _distribute_total_across_days(
    start_raw: str | None,
    end_raw: str | None,
    total: int,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
) -> list[tuple[str, int]]:
    """Evenly distribute a total across a span while preserving exact sums."""
    total = int(total or 0)
    if total == 0:
        return []

    start_day, end_day = _resolve_date_span(start_raw, end_raw)
    if not start_day or not end_day:
        return []

    full_days = (end_day - start_day).days + 1
    if full_days <= 0:
        return []

    base, remainder = divmod(total, full_days)
    distributed: list[tuple[str, int]] = []
    for day_str, day_offset in _iter_date_span_with_offset(start_raw, end_raw, date_from=date_from, date_to=date_to):
        value = base + (1 if day_offset < remainder else 0)
        if value:
            distributed.append((day_str, value))
    return distributed


def _build_daily_activity_data(
    db,
    lf_b: str,
    lp_b: tuple,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
) -> list[dict]:
    """Build per-day pages/time totals with period contributions spread across their span."""
    daily_totals: dict[str, dict[str, int]] = {}
    session_totals_by_book = _load_book_session_totals(db, lf_b, lp_b)

    def _ensure(date_str: str) -> dict[str, int]:
        return daily_totals.setdefault(date_str, {"pages": 0, "seconds": 0})

    session_filters = []
    session_params: list[str] = []
    if date_from:
        session_filters.append("s.date >= ?")
        session_params.append(date_from)
    if date_to:
        session_filters.append("s.date <= ?")
        session_params.append(date_to)
    session_where = f" AND {' AND '.join(session_filters)}" if session_filters else ""

    for row in db.execute(
        "SELECT s.date, COALESCE(SUM(s.pages), 0) AS pages, COALESCE(SUM(s.duration_seconds), 0) AS seconds "
        "FROM sessions s JOIN books b ON b.id = s.book_id "
        f"WHERE s.date != '' AND {lf_b}{session_where} GROUP BY s.date",
        lp_b + tuple(session_params),
    ).fetchall():
        day = _ensure(row["date"])
        day["pages"] += row["pages"] or 0
        day["seconds"] += row["seconds"] or 0

    period_filters = []
    period_params: list[str] = []
    if date_from:
        period_filters.append("COALESCE(p.end_date, p.start_date) >= ?")
        period_params.append(date_from)
    if date_to:
        period_filters.append("p.start_date <= ?")
        period_params.append(date_to)
    period_where = f" AND {' AND '.join(period_filters)}" if period_filters else ""

    for row in db.execute(
        "SELECT p.book_id, p.start_date, p.end_date, p.pages, COALESCE(p.duration_seconds, 0) AS duration_seconds, b.format "
        "FROM periods p JOIN books b ON b.id = p.book_id "
        f"WHERE p.start_date != '' AND {lf_b} "
        "AND (p.pages > 0 OR COALESCE(p.duration_seconds, 0) > 0)"
        f"{period_where}",
        lp_b + tuple(period_params),
    ).fetchall():
        book_totals = session_totals_by_book.get(row["book_id"], {"pages": 0, "seconds": 0})
        is_pct_format = (row["format"] or "paper") in ("audiobook", "ebook")
        total_period_seconds = _estimate_period_seconds(
            period_pages=row["pages"] or 0,
            explicit_period_seconds=row["duration_seconds"] or 0,
            is_pct_format=is_pct_format,
            fallback_pages=book_totals["pages"],
            fallback_seconds=book_totals["seconds"],
        )

        start_day, end_day = _resolve_date_span(row["start_date"], row["end_date"])
        if start_day and end_day:
            full_days = (end_day - start_day).days + 1
            if full_days > 0:
                clipped_span = list(_iter_date_span_with_offset(
                    row["start_date"],
                    row["end_date"],
                    date_from=date_from,
                    date_to=date_to,
                ))
                if clipped_span:
                    p_total = int(row["pages"] or 0)
                    p_base, p_rem = divmod(p_total, full_days)
                    s_total = int(total_period_seconds or 0)
                    s_base, s_rem = divmod(s_total, full_days)
                    for day_str, day_offset in clipped_span:
                        p_val = p_base + (1 if day_offset < p_rem else 0)
                        s_val = s_base + (1 if day_offset < s_rem else 0)
                        day_obj = _ensure(day_str)
                        if p_val:
                            day_obj["pages"] += p_val
                        if s_val:
                            day_obj["seconds"] += s_val

    return [
        {"date": day_str, "pages": values["pages"], "seconds": values["seconds"]}
        for day_str, values in sorted(daily_totals.items())
    ]


def _build_yearly_book_activity(
    db,
    lf_b: str,
    lp_b: tuple,
) -> dict[str, dict[str, dict]]:
    """Aggregate per-book yearly activity with distinct reading days and inferred time."""
    activity_by_year: dict[str, dict[str, dict]] = {}
    session_totals_by_book = _load_book_session_totals(db, lf_b, lp_b)

    def _ensure_entry(row, day_str: str) -> dict:
        year = (day_str or "")[:4]
        year_map = activity_by_year.setdefault(year, {})
        book_id = row["book_id"]
        if book_id not in year_map:
            year_map[book_id] = {
                "id": book_id,
                "name": row["name"],
                "subtitle": row["subtitle"] or "",
                "author": row["author"] or "",
                "has_cover": bool(row["has_cover"]),
                "cover_hash": row["cover_hash"] or "",
                "total_pages": 0,
                "total_seconds": 0,
                "reading_days": set(),
            }
        return year_map[book_id]

    def _add_day(
        row,
        day_str: str,
        *,
        pages: int = 0,
        seconds: int = 0,
        has_activity: bool = False,
    ) -> None:
        if not day_str or len(day_str) < 4 or not day_str[:4].isdigit():
            return
        entry = _ensure_entry(row, day_str)
        entry["total_pages"] += int(pages or 0)
        entry["total_seconds"] += int(seconds or 0)
        if has_activity or pages or seconds:
            entry["reading_days"].add(day_str)

    for row in db.execute(
        "SELECT s.book_id, b.name, b.subtitle, b.author, b.has_cover, b.cover_hash, "
        "s.date, COALESCE(s.pages, 0) AS pages, COALESCE(s.duration_seconds, 0) AS seconds "
        "FROM sessions s JOIN books b ON b.id = s.book_id "
        f"WHERE s.date != '' AND {lf_b}",
        lp_b,
    ).fetchall():
        _add_day(
            row,
            row["date"],
            pages=row["pages"] or 0,
            seconds=row["seconds"] or 0,
            has_activity=True,
        )

    for row in db.execute(
        "SELECT p.book_id, p.start_date, p.end_date, p.pages, "
        "COALESCE(p.duration_seconds, 0) AS duration_seconds, "
        "b.name, b.subtitle, b.author, b.has_cover, b.cover_hash, b.format "
        "FROM periods p JOIN books b ON b.id = p.book_id "
        f"WHERE p.start_date != '' AND {lf_b} "
        "AND (p.pages > 0 OR COALESCE(p.duration_seconds, 0) > 0 OR p.progress_pct IS NOT NULL)",
        lp_b,
    ).fetchall():
        book_totals = session_totals_by_book.get(row["book_id"], {"pages": 0, "seconds": 0})
        total_period_seconds = _estimate_period_seconds(
            period_pages=row["pages"] or 0,
            explicit_period_seconds=row["duration_seconds"] or 0,
            is_pct_format=(row["format"] or "paper") in ("audiobook", "ebook"),
            fallback_pages=book_totals["pages"],
            fallback_seconds=book_totals["seconds"],
        )

        start_day, end_day = _resolve_date_span(row["start_date"], row["end_date"])
        day_pages = {}
        day_seconds = {}
        span_days = []
        if start_day and end_day:
            full_days = (end_day - start_day).days + 1
            if full_days > 0:
                p_total = int(row["pages"] or 0)
                p_base, p_rem = divmod(p_total, full_days)
                s_total = int(total_period_seconds or 0)
                s_base, s_rem = divmod(s_total, full_days)

                current = start_day
                offset = 0
                while current <= end_day:
                    ds = current.isoformat()
                    span_days.append(ds)
                    p_val = p_base + (1 if offset < p_rem else 0)
                    s_val = s_base + (1 if offset < s_rem else 0)
                    if p_val:
                        day_pages[ds] = p_val
                    if s_val:
                        day_seconds[ds] = s_val
                    current += timedelta(days=1)
                    offset += 1

        if not span_days:
            fallback_day = (row["end_date"] or row["start_date"] or "").strip()
            if fallback_day:
                span_days = [fallback_day]

        for day_str in span_days:
            _add_day(
                row,
                day_str,
                pages=day_pages.get(day_str, 0),
                seconds=day_seconds.get(day_str, 0),
                has_activity=True,
            )

    return activity_by_year


def _collect_activity_events(db, lf: str, lp: tuple, lf_b: str, lp_b: tuple,
                             date_from: str | None = None,
                             date_to: str | None = None) -> list[dict]:
    """Collect raw activity events, agglutinate per (date, book_id), and return
    the merged list sorted by date descending.  When *date_from* / *date_to*
    are given (YYYY-MM-DD strings) only events within that range are included.
    """
    _raw: list[dict] = []
    session_totals_by_book = _load_book_session_totals(db, lf_b, lp_b)

    # Optional date-range SQL fragments
    def _dr(col: str) -> str:
        parts = []
        if date_from:
            parts.append(f"{col} >= ?")
        if date_to:
            parts.append(f"{col} <= ?")
        return (" AND " + " AND ".join(parts)) if parts else ""

    def _dp() -> tuple:
        p: list[str] = []
        if date_from:
            p.append(date_from)
        if date_to:
            p.append(date_to)
        return tuple(p)

    # Sessions
    for rs in db.execute(
        "SELECT s.date, COALESCE(SUM(s.pages), 0) AS pages, COALESCE(SUM(s.duration_seconds), 0) AS duration_seconds, "
        "b.id AS book_id, b.name AS book_name, b.format AS book_format, "
        "b.has_cover, b.cover_hash "
        "FROM sessions s JOIN books b ON b.id = s.book_id "
        f"WHERE s.date != '' AND {lf_b}{_dr('s.date')} "
        "GROUP BY s.date, b.id, b.name, b.format, b.has_cover, b.cover_hash "
        "ORDER BY s.date DESC, b.name COLLATE NOCASE",
        lp_b + _dp(),
    ).fetchall():
        _raw.append({"date": rs["date"], "type": "session", "pages": rs["pages"],
                      "seconds": rs["duration_seconds"], "book_id": rs["book_id"],
                      "book_name": rs["book_name"], "book_format": rs["book_format"] or "paper",
                      "has_cover": bool(rs["has_cover"]),
                      "cover_hash": rs["cover_hash"] or ""})

    # Periods
    for rp in db.execute(
        "SELECT p.start_date, p.end_date, p.pages, COALESCE(p.duration_seconds, 0) AS duration_seconds, "
        "b.id AS book_id, b.name AS book_name, b.format, "
        "b.has_cover, b.cover_hash "
        "FROM periods p JOIN books b ON b.id = p.book_id "
        f"WHERE p.start_date != '' AND {lf_b} "
        "AND (p.pages > 0 OR COALESCE(p.duration_seconds, 0) > 0)"
        f"{' AND COALESCE(p.end_date, p.start_date) >= ?' if date_from else ''}"
        f"{' AND p.start_date <= ?' if date_to else ''} "
        "ORDER BY COALESCE(p.end_date, p.start_date) DESC, p.id DESC",
        lp_b + _dp(),
    ).fetchall():
        book_totals = session_totals_by_book.get(rp["book_id"], {"pages": 0, "seconds": 0})
        is_pct_format = (rp["format"] or "paper") in ("audiobook", "ebook")
        total_period_seconds = _estimate_period_seconds(
            period_pages=rp["pages"] or 0,
            explicit_period_seconds=rp["duration_seconds"] or 0,
            is_pct_format=is_pct_format,
            fallback_pages=book_totals["pages"],
            fallback_seconds=book_totals["seconds"],
        )

        start_day, end_day = _resolve_date_span(rp["start_date"], rp["end_date"])
        day_pages = {}
        day_seconds = {}
        if start_day and end_day:
            full_days = (end_day - start_day).days + 1
            if full_days > 0:
                p_total = int(rp["pages"] or 0)
                p_base, p_rem = divmod(p_total, full_days)
                s_total = int(total_period_seconds or 0)
                s_base, s_rem = divmod(s_total, full_days)

                for day_str, day_offset in _iter_date_span_with_offset(
                    rp["start_date"], rp["end_date"], date_from=date_from, date_to=date_to
                ):
                    p_val = p_base + (1 if day_offset < p_rem else 0)
                    s_val = s_base + (1 if day_offset < s_rem else 0)
                    if p_val:
                        day_pages[day_str] = p_val
                    if s_val:
                        day_seconds[day_str] = s_val

        for day_str in sorted(set(day_pages) | set(day_seconds)):
            _raw.append({
                "date": day_str,
                "type": "period",
                "pages": day_pages.get(day_str, 0),
                "seconds": day_seconds.get(day_str, 0),
                "book_id": rp["book_id"],
                "book_name": rp["book_name"],
                "book_format": rp["format"] or "paper",
                "has_cover": bool(rp["has_cover"]),
                "cover_hash": rp["cover_hash"] or "",
            })

    reading_rows = db.execute(
        "SELECT r.id, r.status, r.book_id, b.name AS book_name, b.has_cover, b.cover_hash "
        "FROM readings r JOIN books b ON b.id = r.book_id "
        f"WHERE {lf_b}", lp_b
    ).fetchall()
    reading_bounds = _load_reading_bounds(db, [row["id"] for row in reading_rows])

    for rr in reading_rows:
        bounds = reading_bounds.get(rr["id"], {})
        start_date_value = bounds.get("start")
        end_date_value = bounds.get("end")
        if start_date_value and (not date_from or start_date_value >= date_from) and (not date_to or start_date_value <= date_to):
            _raw.append({"date": start_date_value, "type": "started", "book_id": rr["book_id"],
                          "book_name": rr["book_name"], "has_cover": bool(rr["has_cover"]),
                          "cover_hash": rr["cover_hash"] or ""})
        if rr["status"] == "finished" and end_date_value and (not date_from or end_date_value >= date_from) and (not date_to or end_date_value <= date_to):
            _raw.append({"date": end_date_value, "type": "finished", "book_id": rr["book_id"],
                          "book_name": rr["book_name"], "has_cover": bool(rr["has_cover"]),
                          "cover_hash": rr["cover_hash"] or ""})

    # Purchased
    dr_buy = ""
    dp_buy: list[str] = []
    if date_from:
        dr_buy += " AND b.purchase_date >= ?"
        dp_buy.append(date_from)
    if date_to:
        dr_buy += " AND b.purchase_date <= ?"
        dp_buy.append(date_to)
    for bk in db.execute(
        f"SELECT b.id, b.name, b.has_cover, b.cover_hash, b.purchase_date, "
        f"b.source_type, b.source_id, b.purchase_price, s.name AS source_name "
        f"FROM books b LEFT JOIN sources s ON s.id = b.source_id "
        f"WHERE {lf} AND b.purchase_date IS NOT NULL AND b.purchase_date != '' "
        f"AND b.source_type IN ('owned','physical_store','web_store') "
        f"AND b.is_gift = 0 "
        f"AND (b.work_id IS NULL OR b.is_primary_edition = 1){dr_buy}",
        lp + tuple(dp_buy),
    ).fetchall():
        _raw.append({"date": bk["purchase_date"], "type": "bought", "book_id": bk["id"],
                      "book_name": bk["name"], "has_cover": bool(bk["has_cover"]),
                      "cover_hash": bk["cover_hash"] or "", "purchase_price": bk["purchase_price"] or "",
                      "source_name": bk["source_name"] or ""})

    # Borrowed
    dr_bor = ""
    dp_bor: list[str] = []
    if date_from:
        dr_bor += " AND b.borrowed_start >= ?"
        dp_bor.append(date_from)
    if date_to:
        dr_bor += " AND b.borrowed_start <= ?"
        dp_bor.append(date_to)
    for bk in db.execute(
        f"SELECT b.id, b.name, b.has_cover, b.cover_hash, b.borrowed_start, b.source_id, "
        f"s.name AS source_name "
        f"FROM books b LEFT JOIN sources s ON s.id = b.source_id "
        f"WHERE {lf} AND b.borrowed_start IS NOT NULL AND b.borrowed_start != '' "
        f"AND b.source_type = 'borrowed' "
        f"AND (b.work_id IS NULL OR b.is_primary_edition = 1){dr_bor}",
        lp + tuple(dp_bor),
    ).fetchall():
        _raw.append({"date": bk["borrowed_start"], "type": "borrowed", "book_id": bk["id"],
                      "book_name": bk["name"], "has_cover": bool(bk["has_cover"]),
                      "cover_hash": bk["cover_hash"] or "", "source_name": bk["source_name"] or ""})

    # Gifted
    dr_gift = ""
    dp_gift: list[str] = []
    if date_from:
        dr_gift += " AND purchase_date >= ?"
        dp_gift.append(date_from)
    if date_to:
        dr_gift += " AND purchase_date <= ?"
        dp_gift.append(date_to)
    for bk in db.execute(
        f"SELECT b.id, b.name, b.has_cover, b.cover_hash, b.purchase_date, "
        f"s.name AS source_name "
        f"FROM books b LEFT JOIN sources s ON s.id = b.source_id "
        f"WHERE {lf_b} AND b.is_gift = 1 AND b.purchase_date IS NOT NULL AND b.purchase_date != '' "
        f"AND (b.work_id IS NULL OR b.is_primary_edition = 1){dr_gift}",
        lp_b + tuple(dp_gift),
    ).fetchall():
        _raw.append({"date": bk["purchase_date"], "type": "gift", "book_id": bk["id"],
                      "book_name": bk["name"], "has_cover": bool(bk["has_cover"]),
                      "cover_hash": bk["cover_hash"] or "",
                      "source_name": bk["source_name"] or ""})

    # Agglutinate
    _agg: dict[tuple[str, str], dict] = {}
    for ev in _raw:
        key = (ev["date"], ev["book_id"])
        if key not in _agg:
            _agg[key] = {
                "date": ev["date"], "book_id": ev["book_id"],
                "book_name": ev["book_name"],
                "book_format": ev.get("book_format") or "paper",
                "has_cover": ev["has_cover"], "cover_hash": ev["cover_hash"],
                "pages": 0, "seconds": 0,
                "started": False, "finished": False,
                "bought": False, "borrowed": False, "gift": False,
                "source_name": "", "purchase_price": "",
            }
        g = _agg[key]
        if ev.get("book_format"):
            g["book_format"] = ev["book_format"]
        t = ev["type"]
        if t in ("session", "period"):
            g["pages"] += ev.get("pages", 0) or 0
            g["seconds"] += ev.get("seconds", 0) or 0
        elif t == "started":
            g["started"] = True
        elif t == "finished":
            g["finished"] = True
        elif t == "bought":
            g["bought"] = True
            g["purchase_price"] = ev.get("purchase_price", "")
            if ev.get("source_name"):
                g["source_name"] = ev["source_name"]
        elif t == "borrowed":
            g["borrowed"] = True
            if ev.get("source_name"):
                g["source_name"] = ev["source_name"]
        elif t == "gift":
            g["gift"] = True
            if ev.get("source_name"):
                g["source_name"] = ev["source_name"]

    return sorted(_agg.values(), key=lambda x: x["date"], reverse=True)


# ── Template filters ─────────────────────────────────────────────────────
@app.template_filter('format_status')
def format_status_filter(status: str) -> str:
    """Format status for display (e.g., 'not-started' -> 'Not Started')."""
    return status.replace('-', ' ').title()


@app.template_filter('format_authors')
def format_authors_filter(value: str) -> str:
    """Format semicolon-separated authors for display."""
    parts = [a.strip() for a in value.split(';') if a.strip()]
    if len(parts) <= 1:
        return value
    return ', '.join(parts[:-1]) + ' and ' + parts[-1]


@app.template_filter('date_ddmmyyyy')
def date_ddmmyyyy_filter(value: str) -> str:
    raw = (value or "").strip()
    if not raw:
        return ""
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            dt = datetime.strptime(raw, fmt)
            return dt.strftime("%d/%m/%Y")
        except ValueError:
            pass
    return raw


@app.template_filter('display_date')
def display_date_filter(value: str) -> str:
    """Wrap a date value in a span with data-date for client-side i18n formatting."""
    from markupsafe import Markup
    raw = (value or "").strip()
    if not raw:
        return ""
    escaped = raw.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    return Markup(f'<span data-date="{escaped}">{escaped}</span>')


@app.template_filter('md_to_html')
def md_to_html_filter(text: str) -> str:
    """Convert Markdown to sanitized HTML."""
    from markupsafe import Markup
    return Markup(render_markdown(text))


# ── Utility helpers ──────────────────────────────────────────────────────
def _slugify(text: str) -> str:
    text = text.lower().strip()
    text = re.sub(r"[^\w\s-]", "", text)
    return re.sub(r"[-\s]+", "-", text).strip("-")


@app.template_filter('format_duration')
def _format_duration(seconds: int) -> str:
    """Convert seconds to human-readable format."""
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    secs = seconds % 60
    if hours > 0:
        return f"{hours}h {minutes}m {secs}s"
    elif minutes > 0:
        return f"{minutes}m {secs}s"
    else:
        return f"{secs}s"


def _srgb_to_linear(value: int) -> float:
    channel = value / 255.0
    return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4


def _linear_to_srgb(value: float) -> int:
    value = max(0.0, min(value, 1.0))
    channel = 12.92 * value if value <= 0.0031308 else 1.055 * value ** (1 / 2.4) - 0.055
    return round(channel * 255)


def _lerp_linear_rgb(
    start: tuple[int, int, int],
    end: tuple[int, int, int],
    fraction: float,
) -> str:
    fraction = max(0.0, min(fraction, 1.0))
    channels = tuple(
        _linear_to_srgb(
            _srgb_to_linear(start_value)
            + fraction * (_srgb_to_linear(end_value) - _srgb_to_linear(start_value))
        )
        for start_value, end_value in zip(start, end)
    )
    return f"rgb({channels[0]} {channels[1]} {channels[2]})"


def _pace_color_from_pace(
    pace: float,
    min_pace: float,
    average_pace: float,
    max_pace: float,
) -> str:
    """Return a red-orange-green linear-light RGB color for a pace."""
    if not pace > 0 or not average_pace > 0 or max_pace <= min_pace:
        return _lerp_linear_rgb(SESSION_PACE_AVERAGE_RGB, SESSION_PACE_AVERAGE_RGB, 0.0)
    if pace == average_pace:
        return _lerp_linear_rgb(SESSION_PACE_AVERAGE_RGB, SESSION_PACE_AVERAGE_RGB, 0.0)
    if pace <= min_pace:
        return _lerp_linear_rgb(SESSION_PACE_MIN_RGB, SESSION_PACE_MIN_RGB, 0.0)
    if pace >= max_pace:
        return _lerp_linear_rgb(SESSION_PACE_MAX_RGB, SESSION_PACE_MAX_RGB, 0.0)
    if min_pace < average_pace < max_pace:
        if pace < average_pace:
            return _lerp_linear_rgb(
                SESSION_PACE_MIN_RGB,
                SESSION_PACE_AVERAGE_RGB,
                (pace - min_pace) / (average_pace - min_pace),
            )
        return _lerp_linear_rgb(
            SESSION_PACE_AVERAGE_RGB,
            SESSION_PACE_MAX_RGB,
            (pace - average_pace) / (max_pace - average_pace),
        )
    return _lerp_linear_rgb(
        SESSION_PACE_MIN_RGB,
        SESSION_PACE_MAX_RGB,
        (pace - min_pace) / (max_pace - min_pace),
    )


def _format_duration_minutes(seconds: int) -> str:
    """Convert seconds to human-readable hours and minutes."""
    total_minutes = max(0, seconds) // 60
    hours, minutes = divmod(total_minutes, 60)
    if hours > 0:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _format_duration_long(seconds: int) -> str:
    """Convert seconds to human-readable format with days for large totals."""
    days = seconds // 86400
    remainder = seconds % 86400
    hours = remainder // 3600
    minutes = (remainder % 3600) // 60
    secs = remainder % 60
    if days > 0:
        return f"{days}d {hours}h {minutes}m {secs}s"
    elif hours > 0:
        return f"{hours}h {minutes}m {secs}s"
    elif minutes > 0:
        return f"{minutes}m {secs}s"
    else:
        return f"{secs}s"


def _format_duration_hms(seconds: int) -> str:
    """Convert seconds to Hours, Minutes, Seconds (no day rounding)."""
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    secs = seconds % 60
    return f"{hours}h {minutes}m {secs}s"


def _normalize_input_date(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            dt = datetime.strptime(value, fmt)
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            pass
    return value


def _parse_optional_page(value: str) -> int | None:
    value = (value or "").strip()
    if not value:
        return None
    try:
        page = int(value)
    except (TypeError, ValueError):
        return None
    return max(1, page)


def _parse_numeric_series_index(value: object) -> float | None:
    """Return a finite numeric series index, if the stored value has one."""
    try:
        series_index = float(str(value or "").strip())
    except (TypeError, ValueError):
        return None
    return series_index if math.isfinite(series_index) else None


def _chapter_numbering_context(
    db: sqlite3.Connection, book_id: str
) -> dict[str, object] | None:
    """Return the preceding numbered-series context for a book's chapters."""
    series_rows = db.execute("""
        SELECT s.id, s.name, bs.series_index
        FROM book_series bs
        JOIN series s ON s.id = bs.series_id
        WHERE bs.book_id = ?
    """, (book_id,)).fetchall()

    candidates = []
    for row in series_rows:
        series_index = _parse_numeric_series_index(row["series_index"])
        if series_index is not None:
            candidates.append({
                "series_id": row["id"],
                "series_name": row["name"],
                "series_index": series_index,
            })

    for candidate in sorted(
        candidates,
        key=lambda value: (value["series_index"], str(value["series_name"]).casefold()),
    ):
        series_books = db.execute("""
            SELECT b.id, b.name, bs.series_index
            FROM book_series bs
            JOIN books b ON b.id = bs.book_id
            WHERE bs.series_id = ? AND b.id != ?
                  AND (b.work_id IS NULL OR b.is_primary_edition = 1)
        """, (candidate["series_id"], book_id)).fetchall()
        previous_books = []
        for series_book in series_books:
            series_index = _parse_numeric_series_index(series_book["series_index"])
            if series_index is not None and series_index < candidate["series_index"]:
                previous_books.append({
                    "id": series_book["id"],
                    "name": series_book["name"],
                    "series_index": series_index,
                })
        if not previous_books:
            continue

        previous_books.sort(
            key=lambda value: (
                value["series_index"],
                str(value["name"]).casefold(),
                value["id"],
            )
        )
        prior_book_ids = [book["id"] for book in previous_books]
        placeholders = ", ".join("?" for _ in prior_book_ids)
        number_offset = db.execute(
            f"SELECT COUNT(*) AS count FROM chapters "
            f"WHERE book_id IN ({placeholders}) AND is_skippable = 0",
            prior_book_ids,
        ).fetchone()["count"]
        previous_book = previous_books[-1]
        return {
            "series_name": candidate["series_name"],
            "previous_book_name": previous_book["name"],
            "number_offset": number_offset,
        }
    return None


def _page_ranges_cover(
    range_start: int, range_end: int, page_ranges: list[tuple[int, int]]
) -> bool:
    """Return whether contiguous page ranges cover an inclusive target range."""
    next_uncovered_page = range_start
    for page_start, page_end in sorted(page_ranges):
        if page_end < next_uncovered_page:
            continue
        if page_start > next_uncovered_page:
            return False
        next_uncovered_page = page_end + 1
        if next_uncovered_page > range_end:
            return True
    return False


def _chapter_completion(
    chapter_start_page: int,
    chapter_end_page: int,
    reading_ranges: list[dict[str, object]],
) -> tuple[bool, str]:
    """Return whether a chapter is complete and the date of its completing activity."""
    covered_ranges = []
    for reading_range in reading_ranges:
        covered_ranges.append((
            int(reading_range["start_page"]),
            int(reading_range["end_page"]),
        ))
        if _page_ranges_cover(chapter_start_page, chapter_end_page, covered_ranges):
            completion_date = str(
                reading_range["date_end"] or reading_range["date_start"] or ""
            )
            return True, completion_date
    return False, ""


def _infer_chapter_readings(
    db: sqlite3.Connection, book_id: str, chapters: list[dict[str, object]]
) -> None:
    """Attach completed reading passes and completion dates to each chapter."""
    if not chapters:
        return

    book = db.execute(
        "SELECT starting_page, format FROM books WHERE id = ?",
        (book_id,),
    ).fetchone()
    if not book or (book["format"] or "paper") in ("audiobook", "ebook"):
        return

    reading_rows = db.execute(
        "SELECT id, reading_number FROM readings WHERE book_id = ? ORDER BY reading_number",
        (book_id,),
    ).fetchall()
    if not reading_rows:
        return

    reading_numbers = {row["id"]: row["reading_number"] for row in reading_rows}
    default_reading_id = reading_rows[0]["id"]
    try:
        first_readable_page = max(1, int(book["starting_page"] or 0))
    except (TypeError, ValueError):
        first_readable_page = 1

    activities_by_reading = {reading_id: [] for reading_id in reading_numbers}
    activity_order = 0
    for session_row in db.execute("""
        SELECT id, date, pages, reading_id, start_page, end_page
        FROM sessions
        WHERE book_id = ?
        ORDER BY id
    """, (book_id,)).fetchall():
        reading_id = session_row["reading_id"]
        if reading_id not in reading_numbers:
            reading_id = default_reading_id
        activities_by_reading[reading_id].append({
            "kind": "session",
            "pages": max(0, int(session_row["pages"] or 0)),
            "start_page": session_row["start_page"],
            "end_page": session_row["end_page"],
            "date_start": session_row["date"] or "",
            "date_end": session_row["date"] or "",
            "sort_date": session_row["date"] or "",
            "order": activity_order,
        })
        activity_order += 1

    for period_row in db.execute("""
        SELECT id, start_date, end_date, pages, reading_id
        FROM periods
        WHERE book_id = ?
        ORDER BY id
    """, (book_id,)).fetchall():
        reading_id = period_row["reading_id"]
        if reading_id not in reading_numbers:
            reading_id = default_reading_id
        start_date = period_row["start_date"] or ""
        end_date = period_row["end_date"] or start_date
        activities_by_reading[reading_id].append({
            "kind": "period",
            "pages": max(0, int(period_row["pages"] or 0)),
            "start_page": None,
            "end_page": None,
            "date_start": start_date,
            "date_end": end_date,
            "sort_date": start_date or end_date,
            "order": activity_order,
        })
        activity_order += 1

    ranges_by_reading: dict[int, list[dict[str, object]]] = {}
    for reading_id, activities in activities_by_reading.items():
        next_page = first_readable_page
        ranges = []
        for activity in sorted(
            activities,
            key=lambda value: (str(value["sort_date"] or "9999-12-31"), value["order"]),
        ):
            pages = int(activity["pages"])
            saved_start_page = activity["start_page"]
            saved_end_page = activity["end_page"]
            if activity["kind"] == "session" and saved_start_page is not None:
                page_start = max(1, int(saved_start_page))
                if saved_end_page is not None:
                    page_end = int(saved_end_page) - 1
                else:
                    page_end = page_start + pages - 1
            elif activity["kind"] == "session" and saved_end_page is not None and pages:
                page_end = int(saved_end_page) - 1
                page_start = max(first_readable_page, page_end - pages + 1)
            elif pages:
                page_start = next_page
                page_end = page_start + pages - 1
            else:
                continue

            if page_end < page_start:
                continue
            next_page = max(next_page, page_end + 1)
            ranges.append({
                "start_page": page_start,
                "end_page": page_end,
                "date_start": activity["date_start"],
                "date_end": activity["date_end"],
            })
        ranges_by_reading[reading_id] = ranges

    for chapter in chapters:
        chapter_readings = []
        chapter_start_page = max(int(chapter["start_page"]), first_readable_page)
        chapter_end_page = int(chapter["end_page"])
        if chapter_start_page > chapter_end_page:
            continue
        for reading_id, ranges in ranges_by_reading.items():
            is_complete, completion_date = _chapter_completion(
                chapter_start_page,
                chapter_end_page,
                ranges,
            )
            if not is_complete:
                continue
            chapter_readings.append({
                "reading_number": reading_numbers[reading_id],
                "completion_date": completion_date,
            })
        chapter["readings"] = chapter_readings
        chapter["reading_count"] = len(chapter_readings)
        chapter["completion_dates"] = list(dict.fromkeys(
            reading["completion_date"]
            for reading in chapter_readings
            if reading["completion_date"]
        ))


def _load_chapters(
    db: sqlite3.Connection, book_id: str
) -> tuple[list[dict[str, object]], dict[str, object] | None]:
    """Load a book's chapters with inclusive page counts and calculated numbers."""
    rows = db.execute("""
        SELECT id, name, start_page, end_page, is_skippable
        FROM chapters
        WHERE book_id = ?
        ORDER BY start_page, end_page, id
    """, (book_id,)).fetchall()
    numbering_context = _chapter_numbering_context(db, book_id) if rows else None
    next_number = int(numbering_context["number_offset"]) if numbering_context else 0
    chapters = []
    for row in rows:
        chapter = dict(row)
        chapter["is_skippable"] = bool(chapter["is_skippable"])
        chapter["page_count"] = chapter["end_page"] - chapter["start_page"] + 1
        chapter["readings"] = []
        chapter["reading_count"] = 0
        chapter["completion_dates"] = []
        if chapter["is_skippable"]:
            chapter["number"] = None
        else:
            next_number += 1
            chapter["number"] = next_number
        chapters.append(chapter)
    _infer_chapter_readings(db, book_id, chapters)
    return chapters, numbering_context


def _load_chapter_read_events(
    db: sqlite3.Connection, library_filter: str, library_params
) -> list[dict[str, object]]:
    """Return one dated event for every inferred chapter completion."""
    chapter_books = db.execute(f"""
        SELECT DISTINCT b.id, b.name, b.subtitle, b.has_cover, b.cover_hash
        FROM books b
        JOIN chapters c ON c.book_id = b.id
        WHERE {library_filter}
        ORDER BY b.name COLLATE NOCASE, b.id
    """, library_params).fetchall()

    events: list[dict[str, object]] = []
    for book in chapter_books:
        chapters, _ = _load_chapters(db, book["id"])
        for chapter in chapters:
            for chapter_reading in chapter["readings"]:
                completion_date = str(chapter_reading["completion_date"] or "")
                if not completion_date:
                    continue
                events.append({
                    "book_id": book["id"],
                    "book_name": book["name"] or "",
                    "book_subtitle": book["subtitle"] or "",
                    "has_cover": bool(book["has_cover"]),
                    "cover_hash": book["cover_hash"] or "",
                    "chapter_name": chapter["name"] or "",
                    "chapter_number": chapter["number"],
                    "start_page": chapter["start_page"],
                    "end_page": chapter["end_page"],
                    "reading_number": chapter_reading["reading_number"],
                    "completion_date": completion_date,
                })
    return events


def _chapter_form_values() -> tuple[tuple[str, int, int, int] | None, str | None]:
    """Validate and normalize a submitted chapter form."""
    name = request.form.get("name", "").strip()
    start_page_value = request.form.get("start_page", "").strip()
    end_page_value = request.form.get("end_page", "").strip()

    if not name:
        return None, "Chapter name is required."
    try:
        start_page = int(start_page_value)
        end_page = int(end_page_value)
    except (TypeError, ValueError):
        return None, "Chapter start and end pages must be whole numbers."
    if start_page < 1 or end_page < 1:
        return None, "Chapter pages must be at least 1."
    if end_page < start_page:
        return None, "Chapter end page cannot be before its start page."

    is_skippable = 1 if request.form.get("is_skippable") == "1" else 0
    return (name, start_page, end_page, is_skippable), None


def _chapter_redirect(book_id: str):
    """Return to the chapter tab after a chapter form submission."""
    return redirect(url_for("book_detail", book_id=book_id, tab="chapters"))


def _collect_languages() -> list[str]:
    """Return a sorted list of unique languages used in the current library."""
    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf, lp = _lib_filter(lib_ids)
    langs: set[str] = set()
    for row in db.execute(f"SELECT language, original_language FROM books WHERE {lf}", lp).fetchall():
        for val in (row["language"], row["original_language"]):
            if val and val.strip():
                langs.add(val.strip())
    return sorted(langs)


def _collect_word_translation_languages(*extra_languages: str) -> list[str]:
    """Return language options for word translations."""
    langs = {
        "Arabic", "Basque", "Catalan", "Chinese", "Czech", "Danish",
        "Dutch", "English", "Finnish", "French", "Galician", "German",
        "Greek", "Hebrew", "Hindi", "Hungarian", "Italian", "Japanese",
        "Korean", "Latin", "Norwegian", "Polish", "Portuguese", "Romanian",
        "Russian", "Spanish", "Swedish", "Turkish", "Ukrainian",
    }
    langs.update(lang for lang in _collect_languages() if lang and lang.strip())
    for value in extra_languages:
        if value and value.strip():
            langs.add(value.strip())

    db = get_db()
    try:
        cols = [r[1] for r in db.execute("PRAGMA table_info(words)").fetchall()]
        if "translation_language" in cols:
            for row in db.execute(
                "SELECT DISTINCT translation_language FROM words WHERE translation_language IS NOT NULL AND translation_language != ''"
            ).fetchall():
                value = (row["translation_language"] or "").strip()
                if value:
                    langs.add(value)
    except sqlite3.Error:
        pass

    return sorted(langs, key=str.casefold)


def _collect_field_values(*fields: str) -> dict[str, list[str]]:
    """Scan books in the current library and return unique values per field."""
    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf, lp = _lib_filter(lib_ids)
    lf_b, lp_b = _lib_filter(lib_ids, "b.library_id")
    # Only query the columns we need
    safe_fields = [f for f in fields if re.match(r'^[a-z_]+$', f)]
    if not safe_fields:
        return {}
    selected_columns = list(safe_fields)
    needs_work_taxonomy = any(field in TAXONOMY_FIELD_NAMES for field in safe_fields)
    if needs_work_taxonomy:
        selected_columns.insert(0, "work_id")
    cols = ", ".join(dict.fromkeys(selected_columns))
    lf, lp = _lib_filter(lib_ids)
    rows = db.execute(f"SELECT {cols} FROM books WHERE {lf}", lp).fetchall()
    effective_rows = (
        _apply_work_taxonomy_to_books(db, rows)
        if needs_work_taxonomy
        else [dict(row) for row in rows]
    )
    buckets: dict[str, set[str]] = {f: set() for f in safe_fields}
    for row in effective_rows:
        for f in safe_fields:
            raw = (row[f] or "").strip()
            if raw:
                for part in raw.split(";"):
                    part = part.strip()
                    if part:
                        buckets[f].add(part)
    suggestions = {f: sorted(vals, key=str.casefold) for f, vals in buckets.items()}
    if "forms" in suggestions:
        suggestions["forms"] = sorted(
            set(suggestions["forms"]) | set(CONTROLLED_FORM_VALUES),
            key=str.casefold,
        )
    return suggestions


def _split_taxonomy_values(raw: str | None) -> list[str]:
    """Return distinct, non-empty taxonomy values while preserving their wording."""
    values: list[str] = []
    seen: set[str] = set()
    for part in (raw or "").split(";"):
        value = part.strip()
        if value and value not in seen:
            seen.add(value)
            values.append(value)
    return values


def _merge_taxonomy_values(raw_values: list[str | None]) -> str:
    """Combine taxonomy strings without preserving duplicate values."""
    values_by_key: dict[str, str] = {}
    for raw in raw_values:
        for value in _split_taxonomy_values(raw):
            values_by_key.setdefault(value.casefold(), value)
    return "; ".join(sorted(values_by_key.values(), key=str.casefold))


def _normalize_taxonomy_values(raw: str | None) -> str:
    """Return taxonomy values in a stable alphabetical, semicolon-delimited form."""
    return "; ".join(sorted(_split_taxonomy_values(raw), key=str.casefold))


def _build_taxonomy_audit(books: list[dict]) -> tuple[dict[str, dict[str, int]], dict[str, dict[str, list[str]]]]:
    """Aggregate taxonomy values and the primary-book titles that use them."""
    counts = {field: {} for field in TAXONOMY_FIELD_NAMES}
    titles = {field: {} for field in TAXONOMY_FIELD_NAMES}

    for book in books:
        title = book.get("name", "")
        for field in TAXONOMY_FIELD_NAMES:
            for value in _split_taxonomy_values(book.get(field)):
                counts[field][value] = counts[field].get(value, 0) + 1
                titles[field].setdefault(value, []).append(title)

    return counts, titles


def _build_taxonomy_index_data(books: list[dict]) -> tuple[list[dict], list[dict]]:
    """Prepare cloud values and CSV audit rows for the taxonomy index."""
    taxonomy_counts, taxonomy_books = _build_taxonomy_audit(books)
    taxonomy_clouds = []
    taxonomy_audit = []
    for taxonomy_field in TAXONOMY_FIELDS:
        field = taxonomy_field["field"]
        counts = taxonomy_counts[field]
        taxonomy_clouds.append({
            **taxonomy_field,
            "all_counts": dict(sorted(counts.items(), key=lambda item: item[0].casefold())),
        })
        taxonomy_audit.append({
            "type": taxonomy_field["csv_label"],
            "counts": counts,
            "books": taxonomy_books[field],
        })
    return taxonomy_clouds, taxonomy_audit


def _build_similar_works(
    db: sqlite3.Connection,
    book_id: str,
    book: dict,
    selected_fields: tuple[str, ...] | None = None,
) -> list[dict]:
    """Return the ten same-library books with field-balanced Dice similarity."""
    active_fields = (
        TAXONOMY_FIELD_NAMES
        if selected_fields is None
        else tuple(field for field in TAXONOMY_FIELD_NAMES if field in selected_fields)
    )
    if not active_fields:
        return []
    active_taxonomy_fields = [TAXONOMY_FIELDS_BY_NAME[field] for field in active_fields]
    book = _apply_work_taxonomy(db, book)
    current_values = {
        field: {
            value.casefold(): value
            for value in _split_taxonomy_values(book.get(field))
        }
        for field in active_fields
    }
    if not any(current_values.values()):
        return []

    taxonomy_columns = ", ".join(active_fields)
    query = (
        "SELECT id, name, subtitle, author, has_cover, cover_hash, work_id, is_primary_edition, "
        f"{taxonomy_columns} FROM books WHERE library_id = ? AND id != ?"
    )
    query_params: list[object] = [book.get("library_id"), book_id]
    if book.get("work_id"):
        query += " AND (work_id IS NULL OR work_id != ?)"
        query_params.append(book["work_id"])

    library_rows = _apply_work_taxonomy_to_books(db, db.execute(
        f"SELECT id, work_id, is_primary_edition, {taxonomy_columns} FROM books WHERE library_id = ?",
        (book.get("library_id"),),
    ).fetchall())
    unique_library_rows: dict[str, dict] = {}
    for library_row in library_rows:
        work_key = library_row.get("work_id") or library_row["id"]
        current = unique_library_rows.get(work_key)
        if current is None or (
            library_row.get("is_primary_edition") and not current.get("is_primary_edition")
        ):
            unique_library_rows[work_key] = library_row
    library_rows = list(unique_library_rows.values())
    library_book_count = len(library_rows)
    document_frequencies = {field: Counter() for field in active_fields}
    for library_row in library_rows:
        for field in active_fields:
            document_frequencies[field].update({
                value.casefold()
                for value in _split_taxonomy_values(library_row[field])
            })

    def value_idf(field: str, value: str) -> float:
        document_frequency = document_frequencies[field].get(value.casefold(), 0)
        return math.log1p(
            (library_book_count - document_frequency + 0.5)
            / (document_frequency + 0.5)
        )

    def value_weight(field: str, value: str) -> float:
        return 1 + math.log1p(value_idf(field, value))

    similar: list[dict] = []
    candidate_rows = _apply_work_taxonomy_to_books(
        db,
        db.execute(query, query_params).fetchall(),
    )
    unique_candidate_rows: dict[str, dict] = {}
    for candidate_row in candidate_rows:
        work_key = candidate_row.get("work_id") or candidate_row["id"]
        current = unique_candidate_rows.get(work_key)
        if current is None or (
            candidate_row.get("is_primary_edition") and not current.get("is_primary_edition")
        ):
            unique_candidate_rows[work_key] = candidate_row
    candidate_rows = list(unique_candidate_rows.values())
    for row in candidate_rows:
        shared_items = []
        shared_count = 0
        total_current_weight = 0.0
        total_candidate_weight = 0.0
        total_shared_weight = 0.0
        for taxonomy_field in active_taxonomy_fields:
            field = taxonomy_field["field"]
            candidate_values = {
                value.casefold(): value
                for value in _split_taxonomy_values(row[field])
            }
            current_field_values = current_values[field]
            shared_keys = current_field_values.keys() & candidate_values.keys()
            current_weight = sum(
                value_weight(field, value) for value in current_field_values.values()
            )
            candidate_weight = sum(
                value_weight(field, value) for value in candidate_values.values()
            )
            if current_weight or candidate_weight:
                shared_weight = sum(
                    value_weight(field, current_field_values[key])
                    for key in shared_keys
                )
                total_current_weight += current_weight
                total_candidate_weight += candidate_weight
                total_shared_weight += shared_weight
            if not shared_keys:
                continue
            shared_items.append({
                "label": taxonomy_field["label"],
                "label_key": taxonomy_field["label_key"],
                "values": sorted(
                    (current_values[field][key] for key in shared_keys),
                    key=str.casefold,
                ),
            })
            shared_count += len(shared_keys)

        total_weight = total_current_weight + total_candidate_weight
        if shared_count and total_weight:
            similarity_score = 2 * total_shared_weight / total_weight * 100
            similar.append({
                "id": row["id"],
                "name": row["name"],
                "subtitle": row["subtitle"],
                "author": row["author"],
                "has_cover": bool(row["has_cover"]),
                "cover_hash": row["cover_hash"] or "",
                "shared_count": shared_count,
                "similarity_score": max(0.0, min(100.0, similarity_score)),
                "shared_items": shared_items,
            })

    similar.sort(key=lambda item: (
        -item["similarity_score"],
        -item["shared_count"],
        (item["name"] or "").casefold(),
    ))
    return similar[:10]


# ── Edition helpers ──────────────────────────────────────────────────────
def _get_work_id(book: dict) -> str:
    """Return the effective work ID for a book (its work_id or its own id if standalone)."""
    return book.get("work_id") or book["id"]


def _get_editions(db, work_id: str) -> list[dict]:
    """Return all editions that share the given work_id, primary first."""
    rows = db.execute(
        "SELECT id, name, subtitle, language, publisher, pages, has_cover, cover_hash, is_primary_edition "
        "FROM books WHERE work_id = ? ORDER BY is_primary_edition DESC, name COLLATE NOCASE",
        (work_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def _get_primary_edition(db, work_id: str) -> dict | None:
    """Return the primary edition row for a work_id, or None."""
    row = db.execute(
        "SELECT * FROM books WHERE work_id = ? AND is_primary_edition = 1 LIMIT 1",
        (work_id,),
    ).fetchone()
    return dict(row) if row else None


def _load_work_taxonomy_map(db, work_ids: list[str | None]) -> dict[str, dict[str, str]]:
    """Load shared classification keyed by work ID."""
    unique_work_ids = [work_id for work_id in dict.fromkeys(work_ids) if work_id]
    if not unique_work_ids:
        return {}
    placeholders = ",".join("?" * len(unique_work_ids))
    columns = ", ".join(TAXONOMY_FIELD_NAMES)
    rows = db.execute(
        f"SELECT work_id, {columns} FROM work_taxonomy WHERE work_id IN ({placeholders})",
        unique_work_ids,
    ).fetchall()
    return {
        row["work_id"]: {
            field: row[field] or ""
            for field in TAXONOMY_FIELD_NAMES
        }
        for row in rows
    }


def _apply_work_taxonomy(
    db,
    book: dict | sqlite3.Row,
    taxonomy_map: dict[str, dict[str, str]] | None = None,
) -> dict:
    """Return a book mapping with its work-level classification applied."""
    result = dict(book)
    work_id = result.get("work_id")
    if not work_id:
        return result
    if taxonomy_map is None:
        taxonomy_map = _load_work_taxonomy_map(db, [work_id])
    shared = taxonomy_map.get(work_id)
    if shared:
        result.update(shared)
    return result


def _apply_work_taxonomy_to_books(db, books: list[dict | sqlite3.Row]) -> list[dict]:
    """Apply shared classification to a list of book mappings in one query."""
    result = [dict(book) for book in books]
    taxonomy_map = _load_work_taxonomy_map(db, [book.get("work_id") for book in result])
    for book in result:
        shared = taxonomy_map.get(book.get("work_id"))
        if shared:
            book.update(shared)
    return result


def _get_work_taxonomy(db, work_id: str) -> dict[str, str] | None:
    """Return the canonical classification for a work, if it exists."""
    return _load_work_taxonomy_map(db, [work_id]).get(work_id)


def _set_book_taxonomy(db, book_id: str, values: dict[str, str]) -> None:
    """Store classification on a standalone book."""
    assignments = ", ".join(f"{field}=?" for field in TAXONOMY_FIELD_NAMES)
    db.execute(
        f"UPDATE books SET {assignments} WHERE id=?",
        tuple(values.get(field, "") for field in TAXONOMY_FIELD_NAMES) + (book_id,),
    )


def _set_work_taxonomy(db, work_id: str, values: dict[str, str]) -> None:
    """Replace a work's classification and clear edition-level copies."""
    columns = ", ".join(TAXONOMY_FIELD_NAMES)
    normalized = {
        field: _merge_taxonomy_values([values.get(field, "")])
        for field in TAXONOMY_FIELD_NAMES
    }
    db.execute(
        f"INSERT INTO work_taxonomy (work_id, {columns}) "
        f"VALUES (?, {','.join('?' for _ in TAXONOMY_FIELD_NAMES)}) "
        f"ON CONFLICT(work_id) DO UPDATE SET "
        + ", ".join(f"{field}=excluded.{field}" for field in TAXONOMY_FIELD_NAMES),
        (work_id, *(normalized[field] for field in TAXONOMY_FIELD_NAMES)),
    )
    assignments = ", ".join(f"{field}=?" for field in TAXONOMY_FIELD_NAMES)
    db.execute(
        f"UPDATE books SET {assignments} WHERE work_id=?",
        tuple("" for _ in TAXONOMY_FIELD_NAMES) + (work_id,),
    )


def _merge_work_taxonomy(
    db,
    work_id: str,
    source_work_ids: list[str | None] | None = None,
) -> None:
    """Merge existing work and edition values into one canonical work record."""
    source_ids = [
        candidate
        for candidate in dict.fromkeys([work_id, *(source_work_ids or [])])
        if candidate
    ]
    values = {field: [] for field in TAXONOMY_FIELD_NAMES}
    taxonomy_map = _load_work_taxonomy_map(db, source_ids)
    for source_id in source_ids:
        shared = taxonomy_map.get(source_id)
        if shared:
            for field in TAXONOMY_FIELD_NAMES:
                values[field].append(shared[field])

    columns = ", ".join(TAXONOMY_FIELD_NAMES)
    for book in db.execute(
        f"SELECT {columns} FROM books WHERE work_id=?",
        (work_id,),
    ).fetchall():
        for field in TAXONOMY_FIELD_NAMES:
            values[field].append(book[field] or "")

    _set_work_taxonomy(
        db,
        work_id,
        {field: _merge_taxonomy_values(values[field]) for field in TAXONOMY_FIELD_NAMES},
    )
    old_work_ids = [source_id for source_id in source_ids if source_id != work_id]
    if old_work_ids:
        placeholders = ",".join("?" * len(old_work_ids))
        db.execute(
            f"DELETE FROM work_taxonomy WHERE work_id IN ({placeholders})",
            old_work_ids,
        )


# ── Source helpers ───────────────────────────────────────────────────────
SOURCE_TYPES = {
    "physical_store": "Physical Store",
    "web_store": "Web Store",
    "library": "Library",
    "person": "Person",
    "event": "Event",
}
PLACE_SOURCE_TYPES = {"physical_store", "library", "event"}
EVENT_SOURCE_TYPES = {"event"}
CLOSABLE_SOURCE_TYPES = {"physical_store", "library"}
PURCHASE_SOURCE_TYPES = {"physical_store", "web_store", "event"}
BORROW_SOURCE_TYPES = {"library", "person"}
GIFT_SOURCE_TYPES = {"person"}


@app.template_filter('source_type_label')
def source_type_label_filter(type_key: str) -> str:
    return SOURCE_TYPES.get(type_key, type_key)


@app.template_filter('source_display_label')
def source_display_label_filter(source: dict | sqlite3.Row | None, include_type: bool = True) -> str:
    """Format a source label, appending location and optionally the source type."""
    if not source:
        return ""

    name = (source["name"] if "name" in source.keys() else source.get("name", "")) if hasattr(source, "keys") else ""
    location = (source["location"] if "location" in source.keys() else source.get("location", "")) if hasattr(source, "keys") else ""
    type_key = (source["type"] if "type" in source.keys() else source.get("type", "")) if hasattr(source, "keys") else ""

    name = (name or "").strip()
    location = (location or "").strip()
    type_label = SOURCE_TYPES.get(type_key, type_key)

    parts = [name]
    if location:
        parts.append(f"({location})")
    if include_type and type_label:
        parts.append(f"({type_label})")
    return " ".join(part for part in parts if part)


def _get_source_by_id(source_id: str) -> dict | None:
    """Look up a source by its ID."""
    db = get_db()
    row = db.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
    if row:
        return dict(row)
    return None


def _format_coordinate(value: float) -> str:
    """Serialize coordinates without unnecessary trailing zeroes."""
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return text or "0"


def _clean_source_place_fields(form, source_type: str) -> tuple[dict | None, str | None]:
    """Validate and normalize source fields, including place metadata."""
    data = {
        "source_type": source_type,
        "name": form.get("name", "").strip(),
        "location": form.get("location", "").strip(),
        "address": "",
        "latitude": "",
        "longitude": "",
        "start_date": "",
        "end_date": "",
        "is_permanently_closed": 0,
        "url": form.get("url", "").strip(),
        "notes": form.get("notes", "").strip(),
    }

    if not data["name"]:
        return None, "Source name is required."

    if source_type in PLACE_SOURCE_TYPES:
        data["address"] = form.get("address", "").strip()
        data["is_permanently_closed"] = (
            1 if source_type in CLOSABLE_SOURCE_TYPES and form.get("is_permanently_closed") else 0
        )
        latitude_raw = form.get("latitude", "").strip()
        longitude_raw = form.get("longitude", "").strip()

        if bool(latitude_raw) != bool(longitude_raw):
            return None, "Latitude and longitude must be provided together."

        if latitude_raw and longitude_raw:
            try:
                latitude = float(latitude_raw)
                longitude = float(longitude_raw)
            except ValueError:
                return None, "Latitude and longitude must be valid decimal numbers."
            if not -90 <= latitude <= 90:
                return None, "Latitude must be between -90 and 90."
            if not -180 <= longitude <= 180:
                return None, "Longitude must be between -180 and 180."
            data["latitude"] = _format_coordinate(latitude)
            data["longitude"] = _format_coordinate(longitude)

    if source_type in EVENT_SOURCE_TYPES:
        start_date_raw = form.get("start_date", "").strip()
        end_date_raw = form.get("end_date", "").strip()
        start_day = None
        end_day = None

        if start_date_raw:
            try:
                start_day = date.fromisoformat(start_date_raw)
            except ValueError:
                return None, "Event start date must be a valid date."
        if end_date_raw:
            try:
                end_day = date.fromisoformat(end_date_raw)
            except ValueError:
                return None, "Event end date must be a valid date."
        if start_day and end_day and end_day < start_day:
            return None, "Event end date cannot be before the start date."

        data["start_date"] = start_day.isoformat() if start_day else ""
        data["end_date"] = end_day.isoformat() if end_day else ""

    return data, None


def _prepare_source_directory_rows(sources: list[dict]) -> tuple[list[dict], list[dict], int]:
    """Decorate source rows for the Sources page and collect map points."""
    sections: list[dict] = []
    map_points: list[dict] = []
    missing_coords = 0

    for type_key, type_label in SOURCE_TYPES.items():
        rows = [dict(source) for source in sources if source.get("type") == type_key]
        for source in rows:
            source["is_place_type"] = type_key in PLACE_SOURCE_TYPES
            source["is_event_type"] = type_key in EVENT_SOURCE_TYPES
            source["is_closable_type"] = type_key in CLOSABLE_SOURCE_TYPES
            source["has_coordinates"] = bool((source.get("latitude") or "").strip() and (source.get("longitude") or "").strip())
            if source["is_place_type"]:
                if source["has_coordinates"]:
                    map_points.append({
                        "id": source.get("id", ""),
                        "name": source.get("name", ""),
                        "type_key": source.get("type", ""),
                        "type_label": type_label,
                        "location": source.get("location", ""),
                        "address": source.get("address", ""),
                        "latitude": source.get("latitude", ""),
                        "longitude": source.get("longitude", ""),
                        "is_permanently_closed": 1 if source.get("is_permanently_closed") else 0,
                        "url": source.get("url", ""),
                    })
                else:
                    missing_coords += 1
        if rows:
            sections.append({
                "key": type_key,
                "label": type_label,
                "sources": rows,
            })

    return sections, map_points, missing_coords


# ═══════════════════════════════════════════════════════════════════════════
# Routes – Catalog (Library)
# ═══════════════════════════════════════════════════════════════════════════


def _build_index_per_reading(db, lib_ids):
    """Build one library entry per *selected reading* across ALL editions.

    Selection logic per edition:
    - 1 reading  → show it
    - >1 readings → show every reading
    """
    lf, lp = _lib_filter(lib_ids)
    taxonomy_columns = ", ".join(TAXONOMY_FIELD_NAMES)
    book_rows = db.execute(
        f"SELECT id, name, subtitle, author, status, pages, starting_page, "
        f"has_cover, cover_hash, publisher, language, publication_date, "
        f"work_id, format, total_time_seconds, tags, {taxonomy_columns} FROM books WHERE {lf}",
        lp,
    ).fetchall()
    effective_book_rows = _apply_work_taxonomy_to_books(db, book_rows)
    bk_map = {book["id"]: book for book in effective_book_rows}
    bids = list(bk_map.keys())
    if not bids:
        return []

    lf_b, lp_b = _lib_filter(lib_ids, "b.library_id")
    rating_avgs = _load_avg_ratings_for_books(db, bids)
    edition_counts = _load_edition_counts_for_work_ids(
        db,
        [book["work_id"] for book in bk_map.values() if book["work_id"]],
    )
    book_session_totals = _load_book_session_totals(db, lf_b, lp_b)

    ph = ",".join("?" * len(bids))
    all_readings = db.execute(
        f"SELECT id, book_id, reading_number, status FROM readings "
        f"WHERE book_id IN ({ph}) ORDER BY book_id, reading_number", bids
    ).fetchall()
    readings_by_book: dict[str, list] = {}
    for r in all_readings:
        readings_by_book.setdefault(r["book_id"], []).append(dict(r))

    selected: list[tuple] = []  # (book_id, reading_id, reading_number, status)
    for bid in bids:
        rlist = readings_by_book.get(bid, [])
        if not rlist:
            selected.append((bid, None, None, bk_map[bid]["status"]))
            continue
        for r in rlist:
            selected.append((bid, r["id"], r["reading_number"], r["status"]))

    # Bulk-fetch per-reading stats
    rids = [s[1] for s in selected if s[1] is not None]
    sess_map: dict[int, dict] = {}
    per_map: dict[int, dict] = {}
    pct_map: dict[int, float] = {}
    if rids:
        rph = ",".join("?" * len(rids))
        for row in db.execute(
            f"SELECT reading_id, SUM(pages) AS tp, SUM(duration_seconds) AS ts, "
            f"COUNT(DISTINCT date) AS rd, MIN(date) AS d0, MAX(date) AS d1 "
            f"FROM sessions WHERE reading_id IN ({rph}) AND date != '' "
            f"GROUP BY reading_id", rids
        ).fetchall():
            sess_map[row["reading_id"]] = dict(row)
        for row in db.execute(
            f"SELECT reading_id, SUM(pages) AS pp, SUM(COALESCE(duration_seconds, 0)) AS ps, "
            f"MIN(start_date) AS p0, MAX(CASE WHEN end_date != '' THEN end_date ELSE start_date END) AS p1 "
            f"FROM periods WHERE reading_id IN ({rph}) "
            f"GROUP BY reading_id", rids
        ).fetchall():
            per_map[row["reading_id"]] = dict(row)
        for row in db.execute(
            f"SELECT reading_id, MAX(pct) AS max_pct FROM ("
            f"SELECT reading_id, MAX(progress_pct) AS pct FROM sessions "
            f"WHERE reading_id IN ({rph}) AND progress_pct IS NOT NULL GROUP BY reading_id "
            f"UNION ALL "
            f"SELECT reading_id, MAX(progress_pct) AS pct FROM periods "
            f"WHERE reading_id IN ({rph}) AND progress_pct IS NOT NULL GROUP BY reading_id"
            f") GROUP BY reading_id", rids + rids
        ).fetchall():
            pct_map[row["reading_id"]] = row["max_pct"] or 0

    books = []
    for bid, rid, rnum, rstatus in selected:
        bk = bk_map[bid]
        sm = sess_map.get(rid, {}) if rid else {}
        pm = per_map.get(rid, {}) if rid else {}

        session_pages = sm.get("tp", 0) or 0
        session_seconds = sm.get("ts", 0) or 0
        reading_days = sm.get("rd", 0) or 0
        first_date = sm.get("d0", "") or ""
        last_date = sm.get("d1", "") or ""
        period_pages = pm.get("pp", 0) or 0
        explicit_period_seconds = pm.get("ps", 0) or 0
        first_period_start = pm.get("p0", "") or ""
        last_period_end = pm.get("p1", "") or ""
        max_pct = pct_map.get(rid, 0) if rid else 0

        book_fmt = bk.get("format", "paper") or "paper"
        is_pct_fmt = book_fmt in ("audiobook", "ebook")
        book_totals = book_session_totals.get(bid, {"pages": 0, "seconds": 0})
        period_seconds = _estimate_period_seconds(
            period_pages=period_pages,
            explicit_period_seconds=explicit_period_seconds,
            is_pct_format=is_pct_fmt,
            session_pages=session_pages,
            session_seconds=session_seconds,
            fallback_pages=book_totals["pages"],
            fallback_seconds=book_totals["seconds"],
        )
        total_pages_display = session_pages + period_pages
        total_seconds_display = session_seconds + period_seconds

        starting_page = bk.get("starting_page", 0) or 0
        total_book_pages = bk.get("pages", 0) or 0
        effective_pages = total_book_pages - starting_page if starting_page > 0 else total_book_pages

        first_candidates = [d for d in (first_date, first_period_start) if d]
        last_candidates = [d for d in (last_date, last_period_end) if d]
        first_activity = min(first_candidates) if first_candidates else None
        last_activity = max(last_candidates) if last_candidates else None

        edition_count = edition_counts.get(bk["work_id"], 1) if bk["work_id"] else 1

        books.append({
            "id": bid,
            "name": bk["name"],
            "subtitle": bk.get("subtitle", "") or "",
            "author": bk.get("author", "") or "",
            "status": rstatus or "reading",
            "pages": bk.get("pages", 0) or 0,
            "effective_pages": effective_pages,
            "pages_read": total_pages_display,
            "max_progress_pct": max_pct,
            "is_pct_format": is_pct_fmt,
            "format": book_fmt,
            "total_time_seconds": bk.get("total_time_seconds", 0) or 0,
            "total_time": _format_duration(total_seconds_display),
            "total_seconds_raw": total_seconds_display,
            "reading_days": reading_days,
            "has_cover": bool(bk.get("has_cover")),
            "cover_hash": bk.get("cover_hash", "") or "",
            "first_session_date": first_activity or "0000-00-00",
            "last_session_date": last_activity or "0000-00-00",
            "avg_rating": rating_avgs.get(bid),
            "publisher": bk.get("publisher", "") or "",
            "language": bk.get("language", "") or "",
            "publication_date": bk.get("publication_date", "") or "",
            "edition_count": edition_count,
            "reading_number": rnum,
            "tags": bk.get("tags", "") or "",
            **{field: bk.get(field, "") or "" for field in TAXONOMY_FIELD_NAMES},
        })

    # Only show reading_number when a book appears more than once
    from collections import Counter
    bid_counts = Counter(b["id"] for b in books)
    for b in books:
        if bid_counts[b["id"]] <= 1:
            b["reading_number"] = None

    return books


# ── Error handlers ───────────────────────────────────────────────────────
@app.errorhandler(404)
def page_not_found(e):
    return render_template("404.html"), 404


@app.route("/")
def dashboard():
    """Dashboard – overview of reading stats, currently reading, streaks, etc."""
    from collections import Counter
    import random

    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf, lp = _lib_filter(lib_ids)
    lf_b, lp_b = _lib_filter(lib_ids, "b.library_id")
    today = date.today()
    today_str = today.isoformat()
    current_year = str(today.year)
    prev_year = str(today.year - 1)
    prev_year_start = f"{prev_year}-01-01"
    same_day_prev_year = f"{prev_year}-{today_str[5:]}"
    taxonomy_columns = ", ".join(TAXONOMY_FIELD_NAMES)

    primary_books = _apply_work_taxonomy_to_books(
        db,
        db.execute(
            "SELECT id, name, author, pages, starting_page, status, source_type, work_id, "
            f"has_cover, cover_hash, format, {taxonomy_columns}, language, is_gift "
            f"FROM books WHERE {lf} AND (work_id IS NULL OR is_primary_edition = 1)",
            lp,
        ).fetchall(),
    )
    primary_book_ids = [book["id"] for book in primary_books]
    avg_ratings = _load_avg_ratings_for_books(db, primary_book_ids)
    daily_data = _build_daily_activity_data(db, lf_b, lp_b)

    # ── Hero stats ribbon ────────────────────────────────────────────────
    unique_authors: set[str] = set()
    total_library_pages = 0
    reading_count = 0
    not_started_count = 0
    wishlist_count = 0
    format_counts: dict[str, int] = Counter()
    source_counts: dict[str, int] = Counter()
    author_counts: dict[str, int] = Counter()
    language_counts: dict[str, int] = Counter()
    rated_values: list[float] = []

    for br in primary_books:
        if br["author"]:
            for a in br["author"].split(";"):
                a = a.strip()
                if a:
                    unique_authors.add(a)
                    author_counts[a] += 1
        bp = br["pages"] or 0
        sp = br["starting_page"] or 0
        total_library_pages += (bp - sp) if sp > 0 else bp
        if br["status"] == "reading":
            reading_count += 1
        elif br["status"] == "not-started":
            not_started_count += 1
        elif br["status"] == "wishlist":
            wishlist_count += 1

        book_fmt = br["format"] or "paper"
        format_counts[book_fmt] += 1
        if br["is_gift"]:
            source_counts["gift"] += 1
        elif br["source_type"]:
            source_counts[br["source_type"]] += 1
        else:
            source_counts["unknown"] += 1

        if br["language"]:
            language_counts[br["language"]] += 1

        avg_value = avg_ratings.get(br["id"])
        if avg_value is not None and avg_value > 0:
            rated_values.append(avg_value)

    total_books_count = len(primary_books)
    finished_count = db.execute(
        "SELECT COUNT(DISTINCT COALESCE(b.work_id, b.id)) FROM books b "
        "JOIN readings r ON r.book_id = b.id "
        f"WHERE {lf_b} AND r.status = 'finished'", lp_b
    ).fetchone()[0]
    owned_count = sum(1 for book in primary_books if book["source_type"] == "owned")

    total_all_seconds = sum(day["seconds"] for day in daily_data)
    total_library_time = _format_duration_long(total_all_seconds)
    total_library_time_hms = _format_duration_hms(total_all_seconds)

    avg_rating = round(sum(rated_values) / len(rated_values), 2) if rated_values else None

    # ── Currently reading books ──────────────────────────────────────────
    book_session_totals = _load_book_session_totals(db, lf_b, lp_b)
    reading_books: list[dict] = []
    for row in db.execute(f"""
        SELECT b.id, b.name, b.author, b.pages, b.starting_page, b.has_cover, b.cover_hash,
               b.format, b.total_time_seconds,
               COALESCE(s.tp, 0) AS session_pages,
               COALESCE(s.ts, 0) AS session_seconds,
               COALESCE(p.pp, 0) AS period_pages,
               COALESCE(p.ps, 0) AS period_seconds,
               s.last_date, p.last_period,
               COALESCE(pct.max_pct, 0) AS max_pct
        FROM books b
        LEFT JOIN (
            SELECT r.book_id, r.id AS reading_id
            FROM readings r
            WHERE r.id = (
                SELECT r2.id
                FROM readings r2
                WHERE r2.book_id = r.book_id
                ORDER BY r2.reading_number DESC, r2.id DESC
                LIMIT 1
            )
        ) current_reading ON current_reading.book_id = b.id
        LEFT JOIN (SELECT reading_id, SUM(pages) AS tp, SUM(duration_seconds) AS ts, MAX(date) AS last_date
                   FROM sessions WHERE date != '' GROUP BY reading_id) s ON s.reading_id = current_reading.reading_id
        LEFT JOIN (SELECT reading_id, SUM(pages) AS pp, SUM(COALESCE(duration_seconds, 0)) AS ps, MAX(end_date) AS last_period
                   FROM periods GROUP BY reading_id) p ON p.reading_id = current_reading.reading_id
        LEFT JOIN (
            SELECT reading_id, MAX(pct) AS max_pct FROM (
                SELECT reading_id, MAX(progress_pct) AS pct FROM sessions WHERE progress_pct IS NOT NULL GROUP BY reading_id
                UNION ALL
                SELECT reading_id, MAX(progress_pct) AS pct FROM periods WHERE progress_pct IS NOT NULL GROUP BY reading_id
            ) GROUP BY reading_id
        ) pct ON pct.reading_id = current_reading.reading_id
        WHERE b.status = 'reading' AND {lf_b}
    """, lp_b).fetchall():
        sp = row["starting_page"] or 0
        tp = row["pages"] or 0
        eff = tp - sp if sp > 0 else tp
        book_fmt = row["format"] or "paper"
        is_pct_fmt = book_fmt in ("audiobook", "ebook")
        book_totals = book_session_totals.get(row["id"], {"pages": 0, "seconds": 0})
        total_seconds_display = row["session_seconds"] + _estimate_period_seconds(
            period_pages=row["period_pages"] or 0,
            explicit_period_seconds=row["period_seconds"] or 0,
            is_pct_format=is_pct_fmt,
            session_pages=row["session_pages"] or 0,
            session_seconds=row["session_seconds"] or 0,
            fallback_pages=book_totals["pages"],
            fallback_seconds=book_totals["seconds"],
        )
        if is_pct_fmt:
            total_read = 0
            remaining = 0
            prog_pct = round(row["max_pct"], 1)
        else:
            total_read = row["session_pages"] + row["period_pages"]
            remaining = max(eff - total_read, 0)
            prog_pct = round(min(total_read / eff * 100, 100), 1) if eff > 0 else 0

        estimated_seconds = 0
        if not is_pct_fmt and remaining > 0 and total_read > 0 and total_seconds_display > 0:
            pages_per_hour = total_read / (total_seconds_display / 3600)
            if pages_per_hour > 0:
                estimated_seconds = int(remaining / pages_per_hour * 3600)
        elif prog_pct > 0 and prog_pct < 100:
            if book_fmt == "audiobook" and row["total_time_seconds"]:
                estimated_seconds = int(row["total_time_seconds"] * (1 - prog_pct / 100))
            elif is_pct_fmt and total_seconds_display > 0:
                estimated_seconds = int(total_seconds_display * (100 - prog_pct) / prog_pct)
        last_candidates = [d for d in (row["last_date"], row["last_period"]) if d]
        last_activity = max(last_candidates) if last_candidates else None
        reading_books.append({
            "id": row["id"],
            "name": row["name"],
            "author": row["author"] or "",
            "has_cover": bool(row["has_cover"]),
            "cover_hash": row["cover_hash"] or "",
            "total_pages": tp,
            "effective_pages": eff,
            "pages_read": total_read,
            "pages_remaining": remaining,
            "progress_pct": prog_pct,
            "estimated_time_left": _format_duration_minutes(estimated_seconds) if estimated_seconds > 0 else "",
            "last_activity": last_activity,
            "format": book_fmt,
            "total_time": _format_duration_minutes(total_seconds_display),
        })
    reading_books.sort(key=lambda b: b["last_activity"] or "0000-00-00", reverse=True)

    # ── This Year at a Glance ────────────────────────────────────────────
    finished_readings_yr = db.execute(
        "SELECT r.id FROM readings r JOIN books b ON b.id = r.book_id "
        f"WHERE r.status = 'finished' AND {lf_b}", lp_b
    ).fetchall()
    reading_bounds = _load_reading_bounds(db, [row["id"] for row in finished_readings_yr])
    finished_dates = [reading_bounds.get(row["id"], {}).get("end") for row in finished_readings_yr]
    books_finished_this_year = sum(1 for finish_date in finished_dates if finish_date and finish_date[:4] == current_year)
    books_finished_prev_ytd = sum(
        1 for finish_date in finished_dates
        if finish_date and prev_year_start <= finish_date <= same_day_prev_year
    )

    pages_this_year = sum(day["pages"] for day in daily_data if day["date"][:4] == current_year)
    time_this_year = sum(day["seconds"] for day in daily_data if day["date"][:4] == current_year)
    pages_prev_ytd = sum(day["pages"] for day in daily_data if prev_year_start <= day["date"] <= same_day_prev_year)
    time_prev_ytd = sum(day["seconds"] for day in daily_data if prev_year_start <= day["date"] <= same_day_prev_year)

    yoy_diff = books_finished_this_year - books_finished_prev_ytd
    yoy_pages_diff = pages_this_year - pages_prev_ytd
    yoy_time_diff = time_this_year - time_prev_ytd

    # ── Recent activity feed (comprehensive events) ──────────────────────
    activity_events = _collect_activity_events(db, lf, lp, lf_b, lp_b)
    recent_activity = activity_events[:50]
    heatmap_books_by_date: dict[str, list[dict]] = {}
    for event in activity_events:
        event_date = event["date"]
        if event_date > today_str:
            continue
        pages = event["pages"] or 0
        seconds = event["seconds"] or 0
        if not pages and not seconds:
            continue
        heatmap_books_by_date.setdefault(event_date, []).append({
            "name": event["book_name"],
            "pages": pages,
            "seconds": seconds,
        })
    for books_for_day in heatmap_books_by_date.values():
        books_for_day.sort(key=lambda book: book["name"].casefold())
    del activity_events

    # ── Last books acquired (50 most recent owned / gifted / borrowed) ──
    last_books_acquired: list[dict] = []
    for row in db.execute(
        f"SELECT b.id, b.name, b.author, b.has_cover, b.cover_hash, b.purchase_date, "
        f"b.purchase_price, b.source_type, b.is_gift, "
        f"s.name AS source_name "
        f"FROM books b LEFT JOIN sources s ON s.id = b.source_id "
        f"WHERE {lf} AND b.source_type = 'owned' "
        f"AND b.purchase_date IS NOT NULL AND b.purchase_date != '' "
        f"AND (b.work_id IS NULL OR b.is_primary_edition = 1) "
        f"ORDER BY b.purchase_date DESC LIMIT 50", lp
    ).fetchall():
        last_books_acquired.append({
            "id": row["id"],
            "name": row["name"],
            "author": row["author"] or "",
            "has_cover": bool(row["has_cover"]),
            "cover_hash": row["cover_hash"] or "",
            "acquired_date": row["purchase_date"],
            "purchase_price": row["purchase_price"] or "",
            "source_name": row["source_name"] or "",
            "source_type": row["source_type"] or "",
            "is_gift": bool(row["is_gift"]),
        })
    for row in db.execute(
        f"SELECT b.id, b.name, b.author, b.has_cover, b.cover_hash, b.borrowed_start, "
        f"b.source_type, s.name AS source_name "
        f"FROM books b LEFT JOIN sources s ON s.id = b.source_id "
        f"WHERE {lf} AND b.source_type = 'borrowed' "
        f"AND b.borrowed_start IS NOT NULL AND b.borrowed_start != '' "
        f"AND (b.work_id IS NULL OR b.is_primary_edition = 1) "
        f"ORDER BY b.borrowed_start DESC LIMIT 50", lp
    ).fetchall():
        last_books_acquired.append({
            "id": row["id"],
            "name": row["name"],
            "author": row["author"] or "",
            "has_cover": bool(row["has_cover"]),
            "cover_hash": row["cover_hash"] or "",
            "acquired_date": row["borrowed_start"],
            "purchase_price": "",
            "source_name": row["source_name"] or "",
            "source_type": row["source_type"] or "",
            "is_gift": False,
        })
    last_books_acquired.sort(key=lambda book: book["acquired_date"] or "0000-00-00", reverse=True)
    last_books_acquired = last_books_acquired[:50]

    # ── Top-rated books ──────────────────────────────────────────────────
    top_rated = [
        {
            "id": book["id"],
            "name": book["name"],
            "author": book["author"] or "",
            "has_cover": bool(book["has_cover"]),
            "cover_hash": book["cover_hash"] or "",
            "rating": round(avg_ratings[book["id"]], 2),
        }
        for book in primary_books
        if avg_ratings.get(book["id"]) is not None and avg_ratings[book["id"]] > 0
    ]
    top_rated.sort(key=lambda x: x["rating"], reverse=True)
    top_rated = top_rated[:25]

    # ── Records: highest rated, longest, shortest, most reread ───────────
    highest_rated_book = top_rated[0] if top_rated else None

    longest_finished = None
    shortest_finished = None
    longest_pages = 0
    shortest_pages = float("inf")
    for bk in db.execute(
        f"SELECT b.id, b.name, b.pages, b.has_cover, b.cover_hash FROM books b "
        f"JOIN readings r ON r.book_id = b.id "
        f"WHERE r.status = 'finished' AND b.pages > 0 AND {lf_b} "
        f"AND (b.work_id IS NULL OR b.is_primary_edition = 1)", lp_b
    ).fetchall():
        p = bk["pages"]
        if p > longest_pages:
            longest_pages = p
            longest_finished = {"name": bk["name"], "id": bk["id"], "pages": p, "has_cover": bool(bk["has_cover"]), "cover_hash": bk["cover_hash"] or ""}
        if p < shortest_pages:
            shortest_pages = p
            shortest_finished = {"name": bk["name"], "id": bk["id"], "pages": p, "has_cover": bool(bk["has_cover"]), "cover_hash": bk["cover_hash"] or ""}

    reread_row = db.execute(
        "SELECT COALESCE(b.work_id, r.book_id) AS wid, COUNT(*) AS cnt FROM readings r "
        "JOIN books b ON b.id = r.book_id "
        f"WHERE {lf_b} GROUP BY wid HAVING cnt > 1 ORDER BY cnt DESC LIMIT 1", lp_b
    ).fetchone()
    most_reread = None
    if reread_row:
        rbk = db.execute(
            "SELECT id, name, has_cover, cover_hash FROM books WHERE (work_id = ? OR id = ?) "
            "ORDER BY is_primary_edition DESC LIMIT 1",
            (reread_row["wid"], reread_row["wid"]),
        ).fetchone()
        if rbk:
            most_reread = {"name": rbk["name"], "id": rbk["id"], "count": reread_row["cnt"],
                           "has_cover": bool(rbk["has_cover"]), "cover_hash": rbk["cover_hash"] or ""}

    # ── Series progress ──────────────────────────────────────────────────
    series_progress = []
    series_query = (
        "SELECT s.id, s.name, COUNT(DISTINCT b.id) AS total, "
        "COUNT(DISTINCT CASE WHEN r.status = 'finished' THEN b.id END) AS finished "
        "FROM series s "
        "JOIN book_series bs ON bs.series_id = s.id "
        "JOIN books b ON b.id = bs.book_id "
        "LEFT JOIN readings r ON r.book_id = b.id AND r.status = 'finished' "
        + ("WHERE s.library_id IN (SELECT id FROM libraries) " if not lib_ids else f"WHERE s.library_id IN ({','.join('?' * len(lib_ids))}) ")
        + "GROUP BY s.id, s.name"
    )
    for row in db.execute(series_query, tuple(lib_ids) if lib_ids else ()).fetchall():
        total_in_series = row["total"] or 0
        if total_in_series <= 0:
            continue
        finished_in_series = row["finished"] or 0
        series_progress.append({
            "name": row["name"],
            "id": row["id"],
            "total": total_in_series,
            "finished": finished_in_series,
            "pct": round(finished_in_series / total_in_series * 100),
        })
    series_progress.sort(key=lambda s: (s["pct"] == 100, -s["pct"], s["name"]))
    series_progress = series_progress[:8]

    # ── TBR (not-started) pile ───────────────────────────────────────────
    cover_strip_limit = 60
    tbr_sort = (request.args.get("tbr_sort") or "random").strip()
    try:
        tbr_rows = int(request.args.get("tbr_rows", 1))
    except (TypeError, ValueError):
        tbr_rows = 1
    tbr_rows = max(1, min(tbr_rows, 6))
    acquisition_date_expr = "COALESCE(NULLIF(borrowed_start, ''), NULLIF(purchase_date, ''), '0001-01-01')"
    tbr_sort_map = {
        "random": "RANDOM()",
        "recent": f"{acquisition_date_expr} DESC, COALESCE(author, '') COLLATE NOCASE ASC, name COLLATE NOCASE ASC",
        "oldest": f"{acquisition_date_expr} ASC, COALESCE(author, '') COLLATE NOCASE ASC, name COLLATE NOCASE ASC",
    }
    if tbr_sort not in tbr_sort_map:
        tbr_sort = "random"
    tbr_books = db.execute(
        f"SELECT id, name, has_cover, cover_hash, author FROM books "
        f"WHERE {lf} AND status = 'not-started' AND (work_id IS NULL OR is_primary_edition = 1) "
        f"ORDER BY {tbr_sort_map[tbr_sort]} LIMIT {cover_strip_limit * tbr_rows}", lp
    ).fetchall()
    tbr_list = [{"id": b["id"], "name": b["name"], "author": b["author"] or "",
                 "has_cover": bool(b["has_cover"]), "cover_hash": b["cover_hash"] or ""} for b in tbr_books]

    if request.args.get("dashboard_fragment") == "tbr":
        return render_template(
            "_dashboard_tbr_section.html",
            not_started_count=not_started_count,
            tbr_sort=tbr_sort,
            tbr_rows=tbr_rows,
            tbr_list=tbr_list,
        )

    # ── Wishlist (to-buy) pile ──────────────────────────────────────────
    wishlist_books = db.execute(
        f"SELECT id, name, has_cover, cover_hash, author FROM books "
        f"WHERE {lf} AND status = 'wishlist' AND (work_id IS NULL OR is_primary_edition = 1) "
        f"ORDER BY RANDOM() LIMIT {cover_strip_limit}", lp
    ).fetchall()
    wishlist_list = [{"id": b["id"], "name": b["name"], "author": b["author"] or "",
                      "has_cover": bool(b["has_cover"]), "cover_hash": b["cover_hash"] or ""} for b in wishlist_books]

    # ── Author spotlight (4 random authors) ──────────────────────────────
    spotlight_authors: list[dict] = []
    spotlight_author_counts: Counter[str] = Counter()
    author_canonical_map = _get_author_canonical_map(db)
    for author_name, count in author_counts.items():
        spotlight_author_counts[_resolve_author_page_name(author_name, author_canonical_map)] += count

    if spotlight_author_counts:
        all_author_names = list(spotlight_author_counts.keys())
        chosen = random.sample(all_author_names, min(4, len(all_author_names)))
        for author_name in chosen:
            author_row = db.execute("SELECT name, has_photo, photo_hash FROM authors WHERE name = ?",
                                     (author_name,)).fetchone()
            spotlight_authors.append({
                "name": author_name,
                "count": spotlight_author_counts[author_name],
                "has_photo": bool(author_row["has_photo"]) if author_row else False,
                "photo_hash": (author_row["photo_hash"] or "") if author_row else "",
            })

    # ── Library health nudges ────────────────────────────────────────────
    books_without_cover = db.execute(
        f"SELECT COUNT(*) FROM books WHERE {lf} AND (has_cover IS NULL OR has_cover = 0)", lp
    ).fetchone()[0]
    finished_unrated = db.execute(
        f"SELECT COUNT(DISTINCT b.id) FROM books b "
        f"JOIN readings r ON r.book_id = b.id "
        f"LEFT JOIN ratings rt ON rt.book_id = b.id "
        f"WHERE r.status = 'finished' AND {lf_b} AND rt.book_id IS NULL", lp_b
    ).fetchone()[0]
    authors_without_photo = db.execute(
        "SELECT COUNT(*) FROM authors WHERE (has_photo IS NULL OR has_photo = 0) AND name != 'Anonymous'"
    ).fetchone()[0]
    taxonomy_missing_counts = {}
    for taxonomy_field in TAXONOMY_FIELDS:
        field = taxonomy_field["field"]
        taxonomy_missing_counts[field] = sum(
            1 for book in primary_books if not (book.get(field) or "").strip()
        )
    has_taxonomy_gaps = any(taxonomy_missing_counts.values())
    abandoned_count = db.execute(
        f"SELECT COUNT(*) FROM books WHERE {lf} AND status = 'abandoned' "
        f"AND (work_id IS NULL OR is_primary_edition = 1)", lp
    ).fetchone()[0]
    books_without_pages = db.execute(
        f"SELECT COUNT(*) FROM books WHERE {lf} AND (pages IS NULL OR pages = 0) "
        f"AND format NOT IN ('audiobook') AND (work_id IS NULL OR is_primary_edition = 1)", lp
    ).fetchone()[0]
    books_without_summary = db.execute(
        f"SELECT COUNT(*) FROM books WHERE {lf} AND (summary IS NULL OR summary = '') "
        f"AND (work_id IS NULL OR is_primary_edition = 1)", lp
    ).fetchone()[0]
    books_without_author = db.execute(
        f"SELECT COUNT(*) FROM books WHERE {lf} AND (author IS NULL OR author = '') "
        f"AND (work_id IS NULL OR is_primary_edition = 1)", lp
    ).fetchone()[0]

    # ── Word of the Day (per language) & Quote of the Day ────────────────
    word_of_the_day: dict[str, dict] = {}
    for lang_row in db.execute(
        f"SELECT DISTINCT b.language FROM words w "
        f"JOIN books b ON b.id = w.book_id "
        f"WHERE {lf_b} AND b.language IS NOT NULL AND b.language != ''", lp_b
    ).fetchall():
        lang = lang_row["language"]
        row = db.execute(
            f"SELECT w.id AS word_id, w.word, w.definition, w.synonyms, w.translation, w.translation_language, b.name AS book_name, b.id AS book_id "
            f"FROM words w JOIN books b ON b.id = w.book_id "
            f"WHERE {lf_b} AND b.language = ? ORDER BY RANDOM() LIMIT 1",
            (*lp_b, lang),
        ).fetchone()
        if row:
            word_of_the_day[lang] = dict(row)

    quote_of_the_day = None
    qotd_row = db.execute(
        f"SELECT q.text, q.page, b.name AS book_name, b.author, b.id AS book_id, b.language "
        f"FROM quotes q JOIN books b ON b.id = q.book_id "
        f"WHERE {lf_b} ORDER BY RANDOM() LIMIT 1", lp_b
    ).fetchone()
    if qotd_row:
        quote_of_the_day = dict(qotd_row)

    return render_template(
        "dashboard.html",
        # Hero ribbon
        total_books=total_books_count,
        total_library_pages=total_library_pages,
        total_library_time=total_library_time,
        total_library_time_hms=total_library_time_hms,
        unique_authors=len(unique_authors),
        finished_count=finished_count,
        reading_count=reading_count,
        not_started_count=not_started_count,
        wishlist_count=wishlist_count,
        owned_count=owned_count,
        avg_rating=avg_rating,
        # Currently reading
        reading_books=reading_books,
        # Daily data for JS (streaks, heatmap)
        daily_data=daily_data,
        heatmap_books_by_date=heatmap_books_by_date,
        # This year
        current_year=current_year,
        books_finished_this_year=books_finished_this_year,
        pages_this_year=pages_this_year,
        time_this_year=_format_duration_long(time_this_year),
        yoy_diff=yoy_diff,
        # Recent activity
        recent_activity=recent_activity,
        # Last books acquired
        last_books_acquired=last_books_acquired,
        # Top rated
        top_rated=top_rated,
        # Records
        highest_rated_book=highest_rated_book,
        longest_finished=longest_finished,
        shortest_finished=shortest_finished,
        most_reread=most_reread,
        # Format & source
        format_counts=dict(format_counts),
        source_counts=dict(source_counts),
        # Taxonomy health
        taxonomy_fields=TAXONOMY_FIELDS,
        # Series
        series_progress=series_progress,
        # TBR
        tbr_sort=tbr_sort,
        tbr_rows=tbr_rows,
        tbr_list=tbr_list,
        wishlist_list=wishlist_list,
        # Author spotlight
        spotlight_authors=spotlight_authors,
        # Language
        language_counts=dict(language_counts),
        # Library health
        books_without_cover=books_without_cover,
        finished_unrated=finished_unrated,
        authors_without_photo=authors_without_photo,
        taxonomy_missing_counts=taxonomy_missing_counts,
        has_taxonomy_gaps=has_taxonomy_gaps,
        abandoned_count=abandoned_count,
        books_without_pages=books_without_pages,
        books_without_summary=books_without_summary,
        books_without_author=books_without_author,
        # YoY pages/time
        yoy_pages_diff=yoy_pages_diff,
        yoy_time_diff=yoy_time_diff,
        yoy_time_diff_fmt=_format_duration_long(abs(yoy_time_diff)),
        # Spotlights
        word_of_the_day=word_of_the_day,
        quote_of_the_day=quote_of_the_day,
    )


@app.route("/index")
def taxonomy_index():
    """Index of the current library's classification values."""
    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf, lp = _lib_filter(lib_ids)
    taxonomy_columns = ", ".join(TAXONOMY_FIELD_NAMES)
    primary_books = _apply_work_taxonomy_to_books(
        db,
        db.execute(
            "SELECT id, name, work_id, "
            f"{taxonomy_columns} FROM books WHERE {lf} AND (work_id IS NULL OR is_primary_edition = 1)",
            lp,
        ).fetchall(),
    )
    taxonomy_clouds, taxonomy_audit = _build_taxonomy_index_data(primary_books)
    return render_template(
        "taxonomy_index.html",
        taxonomy_clouds=taxonomy_clouds,
        taxonomy_audit=taxonomy_audit,
    )


@app.route("/library")
def index():
    """Library page – list all books in the current library."""
    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf, lp = _lib_filter(lib_ids)
    lf_b, lp_b = _lib_filter(lib_ids, "b.library_id")
    # Use query params if present, otherwise fall back to cookie, then default
    sort1 = request.args.get("sort1") or request.cookies.get("librarium_sort1", "status")
    sort2_param = request.args.get("sort2")
    sort2 = sort2_param if sort2_param is not None else request.cookies.get("librarium_sort2", "last_session")
    status_filter = request.args.get("status_filter") or request.cookies.get("librarium_status_filter", "all")
    show_editions = request.args.get("show_editions") or request.cookies.get("librarium_show_editions", "0")
    show_readings = request.args.get("show_readings") or request.cookies.get("librarium_show_readings", "0")
    tag_filter = request.args.get("tag", "").strip()
    taxonomy_filter = None
    for taxonomy_field in TAXONOMY_FIELDS:
        value = request.args.get(taxonomy_field["filter_param"], "").strip()
        if value:
            taxonomy_filter = {**taxonomy_field, "value": value}
            break
    missing_taxonomy = TAXONOMY_FIELDS_BY_NAME.get(
        request.args.get("missing_taxonomy", "").strip()
    )
    if show_editions != "1":
        show_readings = "0"

    if show_readings == "1":
        books = _build_index_per_reading(db, lib_ids)
    else:
        lf_b, lp_b = _lib_filter(lib_ids, "b.library_id")
        taxonomy_columns = ", ".join(f"b.{field}" for field in TAXONOMY_FIELD_NAMES)
        edition_filter = " AND (b.work_id IS NULL OR b.is_primary_edition = 1)" if show_editions != "1" else ""
        rows = db.execute(f"""
        SELECT
            b.id,
            b.name,
            b.subtitle,
            b.author,
            b.status,
            b.pages,
            b.starting_page,
            b.has_cover,
            b.cover_hash,
            b.publisher,
            b.language,
            b.publication_date,
            b.work_id,
            b.format,
            b.total_time_seconds,
            b.tags,
            {taxonomy_columns},
            COALESCE(sess.total_pages, 0)   AS session_pages,
            COALESCE(sess.total_seconds, 0) AS session_seconds,
            COALESCE(sess.reading_days, 0)  AS reading_days,
            COALESCE(per.period_pages, 0)   AS period_pages,
            COALESCE(per.period_seconds, 0) AS period_seconds,
            sess.first_date,
            sess.last_date,
            per.first_period_start,
            per.last_period_end,
            lr_sess.lr_last_date,
            lr_per.lr_last_period_end,
            COALESCE(pct.max_pct, 0) AS max_progress_pct
        FROM books b
        LEFT JOIN (
            SELECT book_id, MAX(id) AS lr_id
            FROM readings
            GROUP BY book_id
        ) lr ON lr.book_id = b.id
        LEFT JOIN (
            SELECT
                book_id,
                SUM(pages)            AS total_pages,
                SUM(duration_seconds) AS total_seconds,
                COUNT(DISTINCT date)  AS reading_days,
                MIN(date)             AS first_date,
                MAX(date)             AS last_date
            FROM sessions
            WHERE date != ''
            GROUP BY book_id
        ) sess ON sess.book_id = b.id
        LEFT JOIN (
            SELECT
                book_id,
                SUM(pages) AS period_pages,
                SUM(COALESCE(duration_seconds, 0)) AS period_seconds,
                MIN(start_date) AS first_period_start,
                MAX(CASE WHEN end_date != '' THEN end_date ELSE start_date END) AS last_period_end
            FROM periods
            GROUP BY book_id
        ) per ON per.book_id = b.id
        LEFT JOIN (
            SELECT
                reading_id,
                MAX(date) AS lr_last_date
            FROM sessions
            WHERE date != ''
            GROUP BY reading_id
        ) lr_sess ON lr_sess.reading_id = lr.lr_id
        LEFT JOIN (
            SELECT
                reading_id,
                MAX(CASE WHEN end_date != '' THEN end_date ELSE start_date END) AS lr_last_period_end
            FROM periods
            WHERE start_date != ''
            GROUP BY reading_id
        ) lr_per ON lr_per.reading_id = lr.lr_id
        LEFT JOIN (
            SELECT book_id, MAX(pct) AS max_pct FROM (
                SELECT book_id, MAX(progress_pct) AS pct FROM sessions WHERE progress_pct IS NOT NULL GROUP BY book_id
                UNION ALL
                SELECT book_id, MAX(progress_pct) AS pct FROM periods WHERE progress_pct IS NOT NULL GROUP BY book_id
            ) GROUP BY book_id
        ) pct ON pct.book_id = b.id
        WHERE {lf_b}{edition_filter}
        """, lp_b).fetchall()
        rows = _apply_work_taxonomy_to_books(db, rows)

        rating_avgs = _load_avg_ratings_for_books(db, [row["id"] for row in rows])
        edition_counts = _load_edition_counts_for_work_ids(
            db,
            [row["work_id"] for row in rows if row["work_id"]],
        )
        book_session_totals = _load_book_session_totals(db, lf_b, lp_b)

        books = []
        for r in rows:
            total_pages_tracked = r["session_pages"]
            total_seconds_tracked = r["session_seconds"]
            period_pages = r["period_pages"]

            book_fmt = r["format"] or "paper"
            is_pct_fmt = book_fmt in ("audiobook", "ebook")
            book_totals = book_session_totals.get(r["id"], {"pages": 0, "seconds": 0})
            period_seconds = _estimate_period_seconds(
                period_pages=period_pages,
                explicit_period_seconds=r["period_seconds"] or 0,
                is_pct_format=is_pct_fmt,
                session_pages=total_pages_tracked,
                session_seconds=total_seconds_tracked,
                fallback_pages=book_totals["pages"],
                fallback_seconds=book_totals["seconds"],
            )

            total_pages_display = total_pages_tracked + period_pages
            total_seconds_display = total_seconds_tracked + period_seconds

            starting_page = r["starting_page"] or 0
            total_book_pages = r["pages"] or 0
            effective_pages = total_book_pages - starting_page if starting_page > 0 else total_book_pages

            # First / last activity across sessions and periods
            first_candidates = [d for d in (r["first_date"], r["first_period_start"]) if d]
            # For sorting: use last activity from the LATEST reading only
            lr_candidates = [d for d in (r["lr_last_date"], r["lr_last_period_end"]) if d]
            first_activity = min(first_candidates) if first_candidates else None
            last_activity = max(lr_candidates) if lr_candidates else None
            edition_count = edition_counts.get(r["work_id"], 1) if r["work_id"] else 1

            books.append({
                "id": r["id"],
                "name": r["name"],
                "subtitle": r["subtitle"] or "",
                "author": r["author"] or "",
                "status": r["status"] or "reading",
                "pages": r["pages"] or 0,
                "effective_pages": effective_pages,
                "pages_read": total_pages_display,
                "max_progress_pct": r["max_progress_pct"],
                "is_pct_format": is_pct_fmt,
                "format": book_fmt,
                "total_time_seconds": r["total_time_seconds"] or 0,
                "total_time": _format_duration(total_seconds_display),
                "total_seconds_raw": total_seconds_display,
                "reading_days": r["reading_days"],
                "has_cover": bool(r["has_cover"]),
                "cover_hash": r["cover_hash"] or "",
                "first_session_date": first_activity or "0000-00-00",
                "last_session_date": last_activity or "0000-00-00",
                "avg_rating": rating_avgs.get(r["id"]),
                "publisher": r["publisher"] or "",
                "language": r["language"] or "",
                "publication_date": r["publication_date"] or "",
                "edition_count": edition_count,
                "reading_number": None,
                "tags": r["tags"] or "",
                **{field: r[field] or "" for field in TAXONOMY_FIELD_NAMES},
            })

    # Sorting helpers
    class _Rev:
        __slots__ = ("v",)
        def __init__(self, v): self.v = v
        def __lt__(self, o): return self.v > o.v
        def __le__(self, o): return self.v >= o.v
        def __gt__(self, o): return self.v < o.v
        def __ge__(self, o): return self.v <= o.v
        def __eq__(self, o): return self.v == o.v

    STATUS_ORDER = {"reading": 1, "finished": 2, "not-started": 3, "abandoned": 4, "wishlist": 5, "draft": 6}

    def _sort_key_for(criterion, b):
        if criterion == "last_session":
            return (_Rev(b["last_session_date"]),)
        elif criterion == "rating":
            return (_Rev(b["avg_rating"] or 0),)
        elif criterion == "status":
            return (STATUS_ORDER.get(b["status"], 6),)
        elif criterion == "author":
            return (b["author"],)
        elif criterion == "time_read":
            return (_Rev(b["total_seconds_raw"]),)
        else:
            return (b["name"],)

    if status_filter and status_filter != "all":
        books = [b for b in books if b["status"] == status_filter]

    if tag_filter:
        tag_lower = tag_filter.lower()
        books = [b for b in books if tag_lower in [t.strip().lower() for t in b.get("tags", "").split(";") if t.strip()]]
    if taxonomy_filter:
        field = taxonomy_filter["field"]
        value_lower = taxonomy_filter["value"].lower()
        books = [
            book for book in books
            if value_lower in [value.lower() for value in _split_taxonomy_values(book.get(field))]
        ]
    if missing_taxonomy:
        field = missing_taxonomy["field"]
        books = [book for book in books if not (book.get(field) or "").strip()]

    if sort2 and sort2 != sort1:
        books.sort(key=lambda b: _sort_key_for(sort1, b) + _sort_key_for(sort2, b))
    else:
        books.sort(key=lambda b: _sort_key_for(sort1, b) + (b["name"],))

    resp = make_response(render_template(
        "index.html",
        books=books,
        sort1=sort1,
        sort2=sort2,
        status_filter=status_filter,
        show_editions=show_editions,
        show_readings=show_readings,
        tag_filter=tag_filter,
        taxonomy_filter=taxonomy_filter,
        missing_taxonomy=missing_taxonomy,
    ))
    # Persist preferences in cookies (1 year expiry)
    resp.set_cookie("librarium_sort1", sort1, max_age=365*24*3600, samesite="Lax")
    resp.set_cookie("librarium_sort2", sort2 or "", max_age=365*24*3600, samesite="Lax")
    resp.set_cookie("librarium_status_filter", status_filter, max_age=365*24*3600, samesite="Lax")
    resp.set_cookie("librarium_show_editions", show_editions, max_age=365*24*3600, samesite="Lax")
    resp.set_cookie("librarium_show_readings", show_readings, max_age=365*24*3600, samesite="Lax")
    return resp


# ═══════════════════════════════════════════════════════════════════════════
# Routes – Global Stats
# ═══════════════════════════════════════════════════════════════════════════


def _compute_status_timeline(db, lib_ids):
    """Compute book-status counts over time for a library.

    Returns ``{"dates": [...], "series": {"reading": [...], ...}}``.
    Each *work* (group of editions sharing a ``work_id``) or standalone
    book is counted once.  The representative row is the primary edition
    (or the standalone book itself), but readings from **all** editions
    of a work contribute date information so that reading data on
    secondary editions is not lost.

    Transitions on the same date are ordered so that "reading" is always
    processed before terminal statuses ("finished" / "abandoned"),
    preventing alphabetical sort from leaving a book stuck as "reading"
    when a single session covers both start and end.
    """
    from datetime import date as _date, timedelta

    today = _date.today()
    today_s = today.isoformat()
    lf, lp = _lib_filter(lib_ids)
    STATUSES = ["reading", "finished", "not-started", "abandoned"]
    # Sort key: lower = processed first on the same date
    _STATUS_ORDER = {"not-started": 0, "reading": 1, "finished": 2, "abandoned": 2}

    # ── 1. Representative books (primary or standalone) ──────────────────
    books = db.execute(
        "SELECT id, status, purchase_date, borrowed_start, work_id "
        f"FROM books WHERE {lf} "
        "AND COALESCE(status, '') NOT IN ('wishlist', 'draft') "
        "AND (work_id IS NULL OR is_primary_edition = 1)",
        lp,
    ).fetchall()
    if not books:
        return {"dates": [], "series": {s: [] for s in STATUSES}}

    book_map = {b["id"]: dict(b) for b in books}

    # ── 2. For works, find ALL edition IDs (including secondary) ─────────
    work_to_rep = {b["work_id"]: b["id"] for b in books if b["work_id"]}
    # Map: representative_bid → list of all edition book_ids
    editions_map: dict[str, list[str]] = {}
    if work_to_rep:
        work_ids = list(work_to_rep.keys())
        wph = ",".join("?" * len(work_ids))
        for row in db.execute(
            f"SELECT id, work_id FROM books WHERE work_id IN ({wph})",
            work_ids,
        ).fetchall():
            rep_bid = work_to_rep.get(row["work_id"])
            if rep_bid:
                editions_map.setdefault(rep_bid, []).append(row["id"])
    # Standalone books map to themselves
    for bid in book_map:
        if bid not in editions_map:
            editions_map[bid] = [bid]

    # All book IDs we need readings for (including secondary editions)
    all_edition_ids = []
    for elist in editions_map.values():
        all_edition_ids.extend(elist)
    all_edition_ids = list(set(all_edition_ids))
    aph = ",".join("?" * len(all_edition_ids))

    # ── 3. Readings grouped by representative book ───────────────────────
    readings_by_rep: dict[str, list[dict]] = {}
    if all_edition_ids:
        raw_readings = db.execute(
            f"SELECT id, book_id, reading_number, status FROM readings "
            f"WHERE book_id IN ({aph}) ORDER BY book_id, reading_number",
            all_edition_ids,
        ).fetchall()
        # Build reverse map: edition_id → representative_id
        edition_to_rep: dict[str, str] = {}
        for rep_bid, elist in editions_map.items():
            for eid in elist:
                edition_to_rep[eid] = rep_bid
        for r in raw_readings:
            rep = edition_to_rep.get(r["book_id"], r["book_id"])
            readings_by_rep.setdefault(rep, []).append(dict(r))

    all_rids = [r["id"] for rlist in readings_by_rep.values() for r in rlist]

    # ── 4. Session / period date ranges per reading ──────────────────────
    sess_range: dict[int, tuple[str, str]] = {}
    per_range: dict[int, tuple[str, str]] = {}
    if all_rids:
        rph = ",".join("?" * len(all_rids))
        for row in db.execute(
            f"SELECT reading_id, MIN(date) AS d0, MAX(date) AS d1 "
            f"FROM sessions WHERE reading_id IN ({rph}) AND date != '' "
            f"GROUP BY reading_id",
            all_rids,
        ).fetchall():
            sess_range[row["reading_id"]] = (row["d0"], row["d1"])
        for row in db.execute(
            f"SELECT reading_id, "
            f"MIN(start_date) AS d0, "
            f"MAX(CASE WHEN end_date != '' THEN end_date ELSE start_date END) AS d1 "
            f"FROM periods WHERE reading_id IN ({rph}) AND start_date != '' "
            f"GROUP BY reading_id",
            all_rids,
        ).fetchall():
            per_range[row["reading_id"]] = (row["d0"], row["d1"])

    # ── 5. Build status-change events per representative book ────────────
    # Events are (date, sort_key, book_id, new_status) so that on the
    # same date "reading" (key 1) is processed before "finished" (key 2).
    events: list[tuple[str, int, str, str]] = []

    for bid, bk in book_map.items():
        rlist = readings_by_rep.get(bid, [])
        entry = bk["purchase_date"] or bk["borrowed_start"] or ""

        transitions: list[tuple[str, int, str]] = []  # (date, order, status)
        first_start: str | None = None

        for r in rlist:
            rid = r["id"]
            ds = [d for d in (*sess_range.get(rid, ()), *per_range.get(rid, ())) if d]
            if not ds:
                continue
            start, end = min(ds), max(ds)
            if first_start is None or start < first_start:
                first_start = start
            transitions.append((start, _STATUS_ORDER.get("reading", 1), "reading"))
            if r["status"] in ("finished", "abandoned"):
                transitions.append((end, _STATUS_ORDER.get(r["status"], 2), r["status"]))

        if not transitions:
            st = bk["status"] or "not-started"
            transitions.append((entry or today_s, _STATUS_ORDER.get(st, 0), st))
        elif entry and first_start and entry < first_start:
            initial = bk["status"] if bk["status"] in ("draft", "wishlist") else "not-started"
            transitions.insert(0, (entry, _STATUS_ORDER.get(initial, 0), initial))

        transitions.sort()
        for d, _ord, s in transitions:
            events.append((d, _ord, bid, s))

        # Ensure the final state matches the book's actual current status.
        # Reading data from secondary editions can leave the timeline in a
        # state that doesn't match the primary edition's status field.
        actual_st = bk["status"] or "not-started"
        last_st = transitions[-1][2] if transitions else actual_st
        if last_st != actual_st:
            events.append((today_s, _STATUS_ORDER.get(actual_st, 0), bid, actual_st))

    events.sort()
    if not events:
        return {"dates": [], "series": {s: [] for s in STATUSES}}

    # ── 6. Walk the timeline, emitting sampled data points ───────────────
    start_date = _date.fromisoformat(events[0][0])
    total_days = (today - start_date).days + 1
    interval = max(1, total_days // 500)  # approx 500 data points

    current: dict[str, str] = {}  # bid -> status
    counts = {s: 0 for s in STATUSES}

    result_dates: list[str] = []
    result_series: dict[str, list[int]] = {s: [] for s in STATUSES}
    ei = 0
    d = start_date
    day_num = 0

    while d <= today:
        ds = d.isoformat()
        while ei < len(events) and events[ei][0] <= ds:
            _, _ord, bid, new_st = events[ei]
            old_st = current.get(bid)
            if old_st != new_st:
                if old_st and old_st in counts:
                    counts[old_st] -= 1
                counts[new_st] = counts.get(new_st, 0) + 1
                current[bid] = new_st
            ei += 1

        if day_num % interval == 0 or d == today:
            result_dates.append(ds)
            for s in STATUSES:
                result_series[s].append(counts.get(s, 0))

        d += timedelta(days=1)
        day_num += 1

    return {"dates": result_dates, "series": result_series}


@app.route("/stats")
def global_stats():
    """Global statistics page – aggregate reading stats for the current library."""
    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf, lp = _lib_filter(lib_ids)
    lf_b, lp_b = _lib_filter(lib_ids, "b.library_id")

    daily_data = _build_daily_activity_data(db, lf_b, lp_b)
    yearly_book_activity = _build_yearly_book_activity(db, lf_b, lp_b)
    author_canonical_map = _get_author_canonical_map(db)

    pages_by_year: dict[str, int] = {}
    for day in daily_data:
        year = day["date"][:4]
        pages_by_year[year] = pages_by_year.get(year, 0) + (day["pages"] or 0)

    time_by_year: dict[str, int] = {}
    authors_read_by_year: dict[str, int] = {}
    for year, books in yearly_book_activity.items():
        time_by_year[year] = sum(book["total_seconds"] for book in books.values())
        year_authors: set[str] = set()
        for book in books.values():
            if not book["reading_days"]:
                continue
            for author_name in _split_book_authors(book["author"] or ""):
                if author_name.lower() == "anonymous":
                    continue
                year_authors.add(_resolve_author_page_name(author_name, author_canonical_map))
        if year_authors:
            authors_read_by_year[year] = len(year_authors)

    chapters_read_by_year: dict[str, int] = {}
    for chapter_read_event in _load_chapter_read_events(db, lf_b, lp_b):
        completion_year = str(chapter_read_event["completion_date"])[:4]
        if len(completion_year) == 4:
            chapters_read_by_year[completion_year] = (
                chapters_read_by_year.get(completion_year, 0) + 1
            )

    # Books finished by year – count ALL finished readings across all editions
    books_finished_by_year: dict[str, int] = {}
    finished_readings = db.execute(
        "SELECT r.id FROM readings r "
        "JOIN books b ON b.id = r.book_id "
        f"WHERE r.status = 'finished' AND {lf_b}", lp_b
    ).fetchall()
    reading_bounds = _load_reading_bounds(db, [row["id"] for row in finished_readings])
    for row in finished_readings:
        finish_date = reading_bounds.get(row["id"], {}).get("end")
        if finish_date:
            finish_year = finish_date[:4]
            books_finished_by_year[finish_year] = books_finished_by_year.get(finish_year, 0) + 1

    all_years = sorted(
        set(pages_by_year.keys())
        | set(books_finished_by_year.keys())
        | set(time_by_year.keys())
        | set(authors_read_by_year.keys())
        | set(chapters_read_by_year.keys())
    )
    pages_data = [pages_by_year.get(y, 0) for y in all_years]
    books_data = [books_finished_by_year.get(y, 0) for y in all_years]
    chapters_data = [chapters_read_by_year.get(y, 0) for y in all_years]
    time_data = [time_by_year.get(y, 0) for y in all_years]
    authors_read_data = [authors_read_by_year.get(y, 0) for y in all_years]

    # ── Library Stats data ──────────────────────────────────────────────
    all_lib_books = db.execute(
        "SELECT id, name, status, language, original_language, pages, publisher, has_cover, cover_hash, author "
        f"FROM books WHERE {lf} AND (work_id IS NULL OR is_primary_edition = 1)",
        lp,
    ).fetchall()
    avg_ratings = _load_avg_ratings_for_books(db, [book["id"] for book in all_lib_books])

    status_counts: dict[str, int] = Counter()
    language_counts: dict[str, int] = Counter()
    orig_lang_counts: dict[str, int] = Counter()
    publisher_counts: dict[str, int] = Counter()
    all_avg_ratings: list[float] = []   # raw avg ratings for KDE distribution chart
    author_counts: dict[str, int] = Counter()
    rated_sum = 0.0
    rated_count = 0

    for bk in all_lib_books:
        status_counts[bk["status"] or "unknown"] += 1
        if bk["language"]:
            language_counts[bk["language"]] += 1
        else:
            language_counts["Unknown"] += 1
        if bk["original_language"]:
            orig_lang_counts[bk["original_language"]] += 1
        else:
            orig_lang_counts["Unknown"] += 1
        if bk["publisher"]:
            publisher_counts[bk["publisher"]] += 1
        else:
            publisher_counts["Unknown"] += 1

        # Author split
        if bk["author"]:
            for a in bk["author"].split(";"):
                a = a.strip()
                if a:
                    author_counts[a] += 1

        # Rating
        avg = avg_ratings.get(bk["id"])
        if avg is not None and avg > 0:
            rated_sum += avg
            rated_count += 1
            all_avg_ratings.append(round(avg, 2))

    # Top 10 authors for bar chart
    top_authors = author_counts.most_common(10)

    # Format status labels
    status_labels_map = {"reading": "Reading", "finished": "Finished", "not-started": "Not Started", "abandoned": "Abandoned", "wishlist": "Wishlist", "draft": "Draft"}
    status_chart = {status_labels_map.get(k, k.title()): v for k, v in status_counts.items()}

    # Remove 'Unknown' entries from all count maps — they don't represent a real value
    def _remove_unknown(d: dict) -> dict:
        return {k: v for k, v in d.items() if str(k).strip().lower() != 'unknown' and str(k).strip() != ''}

    language_counts_clean = _remove_unknown(dict(language_counts))
    orig_lang_counts_clean = _remove_unknown(dict(orig_lang_counts))
    publisher_counts_clean = _remove_unknown(dict(publisher_counts))
    author_counts_clean = _remove_unknown(dict(author_counts))
    status_chart_clean = {k: v for k, v in status_chart.items() if str(k).strip().lower() != 'unknown'}

    # Prepare publisher chart data: show top N publishers and aggregate the rest as "Other" (computed from cleaned counts)
    TOP_PUBLISHERS_FOR_CHART = 20
    from collections import Counter as _Counter
    pc_counter = _Counter(publisher_counts_clean)
    top_publishers = pc_counter.most_common(TOP_PUBLISHERS_FOR_CHART)
    others_total = sum(publisher_counts_clean.values()) - sum(c for _, c in top_publishers)
    publisher_chart = {k: v for k, v in top_publishers}
    if others_total > 0:
        publisher_chart["Other"] = others_total

    # Books bought by year (based on purchase_date)
    bought_by_year: dict[str, int] = {}
    for row in db.execute(
        "SELECT SUBSTR(purchase_date, 1, 4) AS yr, COUNT(*) AS c "
        f"FROM books WHERE purchase_date != '' AND purchase_date IS NOT NULL AND {lf} "
        "GROUP BY yr ORDER BY yr", lp
    ).fetchall():
        if row["yr"] and len(row["yr"]) == 4:
            bought_by_year[row["yr"]] = row["c"]
    bought_years = sorted(bought_by_year.keys())
    bought_data = [bought_by_year.get(y, 0) for y in bought_years]

    return render_template(
        "stats.html",
        years=all_years,
        pages_data=pages_data,
        books_data=books_data,
        chapters_data=chapters_data,
        time_data=time_data,
        authors_read_data=authors_read_data,
        bought_years=bought_years,
        bought_data=bought_data,
        status_chart=status_chart_clean,
        language_counts=language_counts_clean,
        orig_lang_counts=orig_lang_counts_clean,
        publisher_counts=publisher_counts_clean,
        publisher_chart=publisher_chart,
        author_counts=author_counts_clean,
        all_avg_ratings=all_avg_ratings,
        top_authors=top_authors,
    )


@app.route('/api/cumulative_pages')
def api_cumulative_pages():
    """Return per-date cumulative pages as JSON.

    Query params:
    - book_id: optional, when provided returns data for that book only
    - year: optional, 4-digit year (e.g. 2025) to filter results

    Response: list of {date: 'YYYY-MM-DD', pages: int, cumulative: int}
    """
    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf, lp = _lib_filter(lib_ids)
    lf_b, lp_b = _lib_filter(lib_ids, "b.library_id")
    book_id = request.args.get('book_id')
    year = request.args.get('year')

    date_from = f"{year}-01-01" if year else None
    date_to = f"{year}-12-31" if year else None
    pages_by_date: dict[str, int] = {}

    def _add_pages(day_str: str, pages: int) -> None:
        pages_by_date[day_str] = pages_by_date.get(day_str, 0) + int(pages or 0)

    if book_id:
        session_filters = []
        session_params: list[str] = [book_id]
        if date_from:
            session_filters.append("date >= ?")
            session_params.append(date_from)
        if date_to:
            session_filters.append("date <= ?")
            session_params.append(date_to)
        session_where = f" AND {' AND '.join(session_filters)}" if session_filters else ""
        for row in db.execute(
            "SELECT date, SUM(pages) AS pages FROM sessions "
            f"WHERE date != '' AND book_id = ?{session_where} GROUP BY date",
            tuple(session_params),
        ).fetchall():
            _add_pages(row["date"], row["pages"] or 0)

        period_filters = []
        period_params: list[str] = [book_id]
        if date_from:
            period_filters.append("COALESCE(end_date, start_date) >= ?")
            period_params.append(date_from)
        if date_to:
            period_filters.append("start_date <= ?")
            period_params.append(date_to)
        period_where = f" AND {' AND '.join(period_filters)}" if period_filters else ""
        for row in db.execute(
            "SELECT start_date, end_date, pages FROM periods "
            f"WHERE start_date != '' AND pages > 0 AND book_id = ?{period_where}",
            tuple(period_params),
        ).fetchall():
            for day_str, pages in _distribute_total_across_days(
                row["start_date"],
                row["end_date"],
                row["pages"] or 0,
                date_from=date_from,
                date_to=date_to,
            ):
                _add_pages(day_str, pages)
    else:
        session_filters = []
        session_params: list[str] = []
        if date_from:
            session_filters.append("s.date >= ?")
            session_params.append(date_from)
        if date_to:
            session_filters.append("s.date <= ?")
            session_params.append(date_to)
        session_where = f" AND {' AND '.join(session_filters)}" if session_filters else ""
        for row in db.execute(
            "SELECT s.date, SUM(s.pages) AS pages FROM sessions s JOIN books b ON b.id = s.book_id "
            f"WHERE s.date != '' AND {lf_b}{session_where} GROUP BY s.date",
            lp_b + tuple(session_params),
        ).fetchall():
            _add_pages(row["date"], row["pages"] or 0)

        period_filters = []
        period_params: list[str] = []
        if date_from:
            period_filters.append("COALESCE(p.end_date, p.start_date) >= ?")
            period_params.append(date_from)
        if date_to:
            period_filters.append("p.start_date <= ?")
            period_params.append(date_to)
        period_where = f" AND {' AND '.join(period_filters)}" if period_filters else ""
        for row in db.execute(
            "SELECT p.start_date, p.end_date, p.pages FROM periods p JOIN books b ON b.id = p.book_id "
            f"WHERE p.start_date != '' AND p.pages > 0 AND {lf_b}{period_where}",
            lp_b + tuple(period_params),
        ).fetchall():
            for day_str, pages in _distribute_total_across_days(
                row["start_date"],
                row["end_date"],
                row["pages"] or 0,
                date_from=date_from,
                date_to=date_to,
            ):
                _add_pages(day_str, pages)

    out = []
    cum = 0
    for day_str in sorted(pages_by_date):
        pages = pages_by_date[day_str]
        if not pages:
            continue
        cum += pages
        out.append({'date': day_str, 'pages': pages, 'cumulative': cum})

    return jsonify(out)


@app.route("/api/status_timeline")
def api_status_timeline():
    """Return status-count timeseries for the stacked area chart."""
    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf, lp = _lib_filter(lib_ids)
    lf_b, lp_b = _lib_filter(lib_ids, "b.library_id")
    return jsonify(_compute_status_timeline(db, lib_ids))


@app.route('/api/cumulative_pages_per_book')
def api_cumulative_pages_per_book():
    """Return per-book cumulative pages for a given year as JSON.

    Query params:
    - year: required, 4-digit year (e.g. 2025)

    Response: { labels: [dates], datasets: [ { book_id, label, data: [cumulative_values], total } ] }
    """
    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf, lp = _lib_filter(lib_ids)
    lf_b, lp_b = _lib_filter(lib_ids, "b.library_id")
    year = request.args.get('year')
    if not year:
        return jsonify({"error": "year query parameter required"}), 400

    year_start = f"{year}-01-01"
    year_end = f"{year}-12-31"
    year_int = int(year)

    book_info = {
        row["id"]: {
            "name": row["name"],
            "color": (row["cover_color"] or "").strip() or "#888888",
        }
        for row in db.execute(
            f"SELECT id, name, cover_color FROM books WHERE {lf}",
            lp,
        ).fetchall()
    }

    book_map: dict[str, dict] = {}
    all_dates: set[str] = set()

    def _ensure_book(book_id_value: str) -> dict:
        if book_id_value not in book_map:
            info = book_info.get(book_id_value, {"name": book_id_value, "color": "#888888"})
            book_map[book_id_value] = {
                "name": info["name"],
                "color": info["color"],
                "dates": {},
                "carry_over": 0,
            }
        return book_map[book_id_value]

    for row in db.execute(
        "SELECT s.book_id, s.date, SUM(s.pages) AS pages FROM sessions s JOIN books b ON b.id = s.book_id "
        f"WHERE s.date != '' AND s.date <= ? AND {lf_b} GROUP BY s.book_id, s.date",
        (year_end,) + lp_b,
    ).fetchall():
        book_entry = _ensure_book(row["book_id"])
        day_str = row["date"]
        pages = int(row["pages"] or 0)
        if day_str < year_start:
            book_entry["carry_over"] += pages
        else:
            book_entry["dates"][day_str] = book_entry["dates"].get(day_str, 0) + pages
            all_dates.add(day_str)

    for row in db.execute(
        "SELECT p.book_id, p.start_date, p.end_date, p.pages FROM periods p JOIN books b ON b.id = p.book_id "
        f"WHERE p.start_date != '' AND p.pages > 0 AND p.start_date <= ? AND {lf_b}",
        (year_end,) + lp_b,
    ).fetchall():
        book_entry = _ensure_book(row["book_id"])
        for day_str, pages in _distribute_total_across_days(
            row["start_date"],
            row["end_date"],
            row["pages"] or 0,
            date_to=year_end,
        ):
            if day_str < year_start:
                book_entry["carry_over"] += pages
            else:
                book_entry["dates"][day_str] = book_entry["dates"].get(day_str, 0) + pages
                all_dates.add(day_str)

    book_map = {bid: info for bid, info in book_map.items() if info["dates"]}
    if not book_map:
        return jsonify({'labels': [], 'datasets': []})

    # Build per-book anchor points so the chart shows a step pattern:
    # - For each reading day, also add the day before with the previous
    #   cumulative value so the line is flat during idle periods and jumps
    #   on the actual reading day.
    # - Books starting this year (carry_over==0): day before first read → 0
    # - Books starting in a previous year: Jan 1 → carry_over value
    for bid, info in book_map.items():
        if not info['dates']:
            continue
        book_dates = sorted(info['dates'].keys())
        carry = info['carry_over']
        anchors: dict[str, int] = {}

        cum = carry
        for i, d in enumerate(book_dates):
            prev_cum = cum
            try:
                dt = date.fromisoformat(d)
                prev_dt = dt - timedelta(days=1)
                prev_s = prev_dt.isoformat()
                # Don't overwrite an actual reading day with an anchor
                if prev_s not in info['dates'] and prev_s not in anchors:
                    if prev_dt.year == year_int:
                        anchors[prev_s] = prev_cum
            except Exception:
                pass
            cum += int(info['dates'][d])

        # For books started in a previous year, anchor Jan 1 with carry_over
        if carry > 0:
            jan1 = year_start
            if jan1 not in info['dates'] and jan1 not in anchors:
                anchors[jan1] = carry

        info['anchors'] = anchors
        all_dates.update(anchors.keys())

    labels = sorted(all_dates)

    datasets = []
    for bid, info in book_map.items():
        dates = info['dates']
        if not dates:
            continue
        carry = info.get('carry_over', 0)
        anchors = info.get('anchors', {})
        book_dates = sorted(dates.keys())
        first_date = book_dates[0]
        # Find the earliest relevant date for this book (anchor or reading)
        all_book_dates = sorted(set(book_dates) | set(anchors.keys()))
        earliest = all_book_dates[0] if all_book_dates else first_date

        cum = carry
        series = []
        for d in labels:
            if d < earliest:
                series.append(None)
            elif d in dates:
                cum += int(dates[d])
                series.append(cum)
            elif d in anchors:
                series.append(anchors[d])
            else:
                series.append(None)

        # last non-null value as total
        total = 0
        for v in reversed(series):
            if v is not None:
                total = v
                break

        datasets.append({
            'book_id': bid,
            'label': info['name'],
            'color': info.get('color', '#888888'),
            'data': series,
            'total': total,
        })

    return jsonify({'labels': labels, 'datasets': datasets})


@app.route("/stats/year/<year>")
def stats_year(year: str):
    """Yearly statistics page."""
    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf, lp = _lib_filter(lib_ids)
    lf_b, lp_b = _lib_filter(lib_ids, "b.library_id")

    year_int = int(year)
    year_start = date(year_int, 1, 1)
    year_end = date(year_int, 12, 31)
    date_from = year_start.isoformat()
    date_to = year_end.isoformat()
    daily_year_data = _build_daily_activity_data(db, lf_b, lp_b, date_from=date_from, date_to=date_to)
    book_session_totals = _load_book_session_totals(db, lf_b, lp_b)

    year_sessions = []
    for row in db.execute(f"""
        SELECT s.date, s.pages, s.duration_seconds, s.book_id, b.name AS book_name
        FROM sessions s
        JOIN books b ON b.id = s.book_id
        WHERE s.date >= ? AND s.date <= ? AND {lf_b}
        ORDER BY s.date
    """, (date_from, date_to) + lp_b).fetchall():
        year_sessions.append(dict(row))

    year_periods = []
    for row in db.execute(f"""
        SELECT p.start_date, p.end_date, p.pages, p.note,
               COALESCE(p.duration_seconds, 0) AS duration_seconds,
               b.name AS book_name, p.book_id, b.format
        FROM periods p
        JOIN books b ON b.id = p.book_id
        WHERE p.start_date != '' AND COALESCE(p.end_date, p.start_date) >= ? AND p.start_date <= ? AND {lf_b}
        ORDER BY COALESCE(p.end_date, p.start_date)
    """, (date_from, date_to) + lp_b).fetchall():
        d = dict(row)
        d["book_id"] = row["book_id"]
        book_totals = book_session_totals.get(row["book_id"], {"pages": 0, "seconds": 0})
        d["duration_seconds"] = _estimate_period_seconds(
            period_pages=row["pages"] or 0,
            explicit_period_seconds=row["duration_seconds"] or 0,
            is_pct_format=(row["format"] or "paper") in ("audiobook", "ebook"),
            fallback_pages=book_totals["pages"],
            fallback_seconds=book_totals["seconds"],
        )
        year_periods.append(d)

    total_pages = sum(day["pages"] for day in daily_year_data)
    total_seconds = sum(day["seconds"] for day in daily_year_data)
    total_pages_tracked = sum(s["pages"] for s in year_sessions)
    total_period_pages = max(total_pages - total_pages_tracked, 0)

    # ── Gantt chart data ───────────────────────────────────────────────
    total_days = (year_end - year_start).days + 1  # 365 or 366

    # (book_id, reading_id) → {name, color, active_dates, …}
    gantt_books: dict[tuple, dict] = {}
    # book_id → count of distinct readings appearing in this year (for labelling)
    book_reading_counts: dict[str, set] = {}

    def _ensure_gantt_entry(bid, rid, name, color, status="", subtitle="", reading_number=None, has_cover=False, cover_hash=""):
        key = (bid, rid)
        if key not in gantt_books:
            gantt_books[key] = {
                "book_id": bid,
                "reading_id": rid,
                "reading_number": reading_number,
                "name": name,
                "subtitle": subtitle or "",
                "color": color or "#888888",
                "status": status,
                "has_cover": bool(has_cover),
                "cover_hash": cover_hash or "",
                "active_dates": set(),
                "has_before": False,
                "has_after": False,
            }
        book_reading_counts.setdefault(bid, set())
        if rid:
            book_reading_counts[bid].add(rid)

    # Sessions in the current year → active dates (per reading)
    for row in db.execute(f"""
        SELECT s.date, s.book_id, s.reading_id, b.name, b.subtitle, b.cover_color, b.status,
               b.has_cover, b.cover_hash, r.reading_number
        FROM sessions s
        JOIN books b ON b.id = s.book_id
        LEFT JOIN readings r ON r.id = s.reading_id
        WHERE SUBSTR(s.date, 1, 4) = ? AND {lf_b}
    """, (year,) + lp_b).fetchall():
        bid = row["book_id"]
        rid = row["reading_id"] or "__none__"
        _ensure_gantt_entry(bid, rid, row["name"], row["cover_color"], row["status"], row["subtitle"], row["reading_number"], row["has_cover"], row["cover_hash"])
        try:
            gantt_books[(bid, rid)]["active_dates"].add(date.fromisoformat(row["date"]))
        except (ValueError, TypeError):
            pass

    # Periods overlapping the current year → expand into active dates (per reading)
    for row in db.execute(f"""
        SELECT p.start_date, p.end_date, p.book_id, p.reading_id, b.name, b.subtitle, b.cover_color, b.status,
               b.has_cover, b.cover_hash, r.reading_number
        FROM periods p
        JOIN books b ON b.id = p.book_id
        LEFT JOIN readings r ON r.id = p.reading_id
        WHERE p.start_date != '' AND COALESCE(p.end_date, p.start_date) >= ? AND p.start_date <= ? AND {lf_b}
    """, (f"{year}-01-01", f"{year}-12-31") + lp_b).fetchall():
        bid = row["book_id"]
        rid = row["reading_id"] or "__none__"
        _ensure_gantt_entry(bid, rid, row["name"], row["cover_color"], row["status"], row["subtitle"], row["reading_number"], row["has_cover"], row["cover_hash"])
        for day_str in _iter_date_span(row["start_date"], row["end_date"]):
            try:
                day_value = date.fromisoformat(day_str)
            except (ValueError, TypeError):
                continue
            if year_start <= day_value <= year_end:
                gantt_books[(bid, rid)]["active_dates"].add(day_value)

    # Check for activity before / after the year for each entry
    for (bid, rid), info in list(gantt_books.items()):
        if rid == "__none__":
            # Legacy data without reading_id – check by book_id
            r = db.execute(
                "SELECT 1 FROM sessions WHERE book_id = ? AND date < ? AND date != '' LIMIT 1",
                (bid, f"{year}-01-01"),
            ).fetchone()
            if r:
                info["has_before"] = True
            r = db.execute(
                "SELECT 1 FROM sessions WHERE book_id = ? AND date > ? LIMIT 1",
                (bid, f"{year}-12-31"),
            ).fetchone()
            if r:
                info["has_after"] = True
            r = db.execute(
                "SELECT 1 FROM periods WHERE book_id = ? AND start_date < ? AND end_date != '' LIMIT 1",
                (bid, f"{year}-01-01"),
            ).fetchone()
            if r:
                info["has_before"] = True
            r = db.execute(
                "SELECT 1 FROM periods WHERE book_id = ? AND end_date > ? LIMIT 1",
                (bid, f"{year}-12-31"),
            ).fetchone()
            if r:
                info["has_after"] = True
        else:
            # Check per reading_id
            r = db.execute(
                "SELECT 1 FROM sessions WHERE reading_id = ? AND date < ? AND date != '' LIMIT 1",
                (rid, f"{year}-01-01"),
            ).fetchone()
            if r:
                info["has_before"] = True
            r = db.execute(
                "SELECT 1 FROM sessions WHERE reading_id = ? AND date > ? LIMIT 1",
                (rid, f"{year}-12-31"),
            ).fetchone()
            if r:
                info["has_after"] = True
            r = db.execute(
                "SELECT 1 FROM periods WHERE reading_id = ? AND start_date < ? AND end_date != '' LIMIT 1",
                (rid, f"{year}-01-01"),
            ).fetchone()
            if r:
                info["has_before"] = True
            r = db.execute(
                "SELECT 1 FROM periods WHERE reading_id = ? AND end_date > ? LIMIT 1",
                (rid, f"{year}-12-31"),
            ).fetchone()
            if r:
                info["has_after"] = True

    # Build gantt_data with active segments
    gantt_data = []
    for (bid, rid), info in gantt_books.items():
        active = sorted(info["active_dates"])
        if not active:
            continue

        # Determine overall span
        span_start = year_start if info["has_before"] else active[0]
        span_end = year_end if info["has_after"] else active[-1]
        start_day = (span_start - year_start).days
        end_day = (span_end - year_start).days

        # Group consecutive active dates into segments
        active_segments = []
        seg_start = active[0]
        seg_end = active[0]
        for d in active[1:]:
            if (d - seg_end).days <= 1:
                seg_end = d
            else:
                active_segments.append({
                    "start": (seg_start - year_start).days,
                    "end": (seg_end - year_start).days,
                })
                seg_start = d
                seg_end = d
        active_segments.append({
            "start": (seg_start - year_start).days,
            "end": (seg_end - year_start).days,
        })

        # Earliest-ever reading date for this reading (or book if no reading_id)
        first_ever = None
        if rid != "__none__":
            r = db.execute(
                "SELECT MIN(date) AS d FROM sessions WHERE reading_id = ? AND date != ''",
                (rid,),
            ).fetchone()
            if r and r["d"]:
                first_ever = r["d"]
            r = db.execute(
                "SELECT MIN(start_date) AS d FROM periods WHERE reading_id = ? AND start_date != ''",
                (rid,),
            ).fetchone()
            if r and r["d"]:
                if first_ever is None or r["d"] < first_ever:
                    first_ever = r["d"]
        else:
            r = db.execute(
                "SELECT MIN(date) AS d FROM sessions WHERE book_id = ? AND date != ''",
                (bid,),
            ).fetchone()
            if r and r["d"]:
                first_ever = r["d"]
            r = db.execute(
                "SELECT MIN(start_date) AS d FROM periods WHERE book_id = ? AND start_date != ''",
                (bid,),
            ).fetchone()
            if r and r["d"]:
                if first_ever is None or r["d"] < first_ever:
                    first_ever = r["d"]

        # Add reading number label for books with multiple readings
        display_name = info["name"]
        has_multi = len(book_reading_counts.get(bid, set())) > 1
        if has_multi and info["reading_number"]:
            display_name = f"{info['name']} (#{info['reading_number']})"

        gantt_data.append({
            "book_id": bid,
            "name": display_name,
            "subtitle": info["subtitle"],
            "color": info["color"],
            "status": info["status"],
            "has_cover": info["has_cover"],
            "cover_hash": info["cover_hash"],
            "start": start_day,
            "end": end_day,
            "segments": active_segments,
            "first_ever": first_ever or "9999-12-31",
        })

    # Sort by first-ever reading session/period, then by name
    gantt_data.sort(key=lambda g: (g["first_ever"], g["name"]))

    # ── Per-book activity summaries for gantt entries ────────────────────
    # Collect full activity events for the year, then attach per book_id
    year_events = _collect_activity_events(
        db, lf, lp, lf_b, lp_b,
        date_from=f"{year}-01-01", date_to=f"{year}-12-31",
    )
    # Group by book_id (agglutinated across the whole year)
    gantt_events: dict[str, dict] = {}
    for ev in year_events:
        bid = ev["book_id"]
        if bid not in gantt_events:
            gantt_events[bid] = {
                "pages": 0, "seconds": 0,
                "book_format": ev.get("book_format") or "paper",
                "started": False, "finished": False,
                "bought": False, "borrowed": False, "gift": False,
                "source_name": "", "purchase_price": "",
            }
        g = gantt_events[bid]
        if ev.get("book_format"):
            g["book_format"] = ev["book_format"]
        g["pages"] += ev.get("pages", 0) or 0
        g["seconds"] += ev.get("seconds", 0) or 0
        if ev.get("started"):
            g["started"] = True
        if ev.get("finished"):
            g["finished"] = True
        if ev.get("bought"):
            g["bought"] = True
            g["purchase_price"] = ev.get("purchase_price", "") or g["purchase_price"]
            g["source_name"] = ev.get("source_name", "") or g["source_name"]
        if ev.get("borrowed"):
            g["borrowed"] = True
            g["source_name"] = ev.get("source_name", "") or g["source_name"]
        if ev.get("gift"):
            g["gift"] = True
    # Attach to gantt_data
    for gd in gantt_data:
        bid = gd.get("book_id", "")
        gd["activity"] = gantt_events.get(bid, {})

    # Determine prev/next years with data
    data_years = {day["date"][:4] for day in _build_daily_activity_data(db, lf_b, lp_b)}
    sorted_years = sorted(data_years)
    prev_year = None
    next_year = None
    if year in sorted_years:
        idx = sorted_years.index(year)
        if idx > 0:
            prev_year = sorted_years[idx - 1]
        if idx < len(sorted_years) - 1:
            next_year = sorted_years[idx + 1]

    return render_template(
        "stats_year.html",
        year=year,
        sessions=year_sessions,
        periods=year_periods,
        total_pages=total_pages,
        total_seconds=total_seconds,
        period_pages=total_period_pages,
        gantt_data=gantt_data,
        prev_year=prev_year,
        next_year=next_year,
    )


@app.route("/stats/year/<year>/time")
def stats_year_time(year: str):
    """Display all books contributing tracked or inferred reading time in a year."""
    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf_b, lp_b = _lib_filter(lib_ids, "b.library_id")

    yearly_book_activity = _build_yearly_book_activity(db, lf_b, lp_b)
    year_books = []
    for book in yearly_book_activity.get(year, {}).values():
        total_seconds = book["total_seconds"] or 0
        if total_seconds <= 0:
            continue
        year_books.append({
            "id": book["id"],
            "name": book["name"],
            "subtitle": book["subtitle"],
            "author": book["author"],
            "has_cover": book["has_cover"],
            "cover_hash": book["cover_hash"],
            "reading_days": len(book["reading_days"]),
            "total_seconds": total_seconds,
            "total_time": _format_duration(total_seconds),
        })

    year_books.sort(key=lambda book: (-book["total_seconds"], book["name"].lower()))
    years_with_time = sorted(
        year_key
        for year_key, books in yearly_book_activity.items()
        if any((book["total_seconds"] or 0) > 0 for book in books.values())
    )
    prev_year = None
    next_year = None
    if year in years_with_time:
        idx = years_with_time.index(year)
        if idx > 0:
            prev_year = years_with_time[idx - 1]
        if idx < len(years_with_time) - 1:
            next_year = years_with_time[idx + 1]

    total_seconds = sum(book["total_seconds"] for book in year_books)
    return render_template(
        "stats_year_time.html",
        year=year,
        books=year_books,
        total_seconds=total_seconds,
        total_time=_format_duration(total_seconds),
        prev_year=prev_year,
        next_year=next_year,
    )


@app.route("/stats/year/<year>/authors")
def stats_year_authors(year: str):
    """Display canonical authors read in a year with book/day/time summaries."""
    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf_b, lp_b = _lib_filter(lib_ids, "b.library_id")
    sort = request.args.get("sort", "time")
    order = request.args.get("order", "desc")
    if sort not in ("name", "books", "days", "time"):
        sort = "time"
    if order not in ("asc", "desc"):
        order = "desc"

    yearly_book_activity = _build_yearly_book_activity(db, lf_b, lp_b)
    author_canonical_map = _get_author_canonical_map(db)
    author_photo_info = {
        row["name"]: row["photo_hash"] or ""
        for row in db.execute("SELECT name, photo_hash FROM authors WHERE has_photo = 1").fetchall()
    }

    author_map: dict[str, dict] = {}
    for book in yearly_book_activity.get(year, {}).values():
        if not book["reading_days"]:
            continue
        book_entry = {
            "id": book["id"],
            "name": book["name"],
            "subtitle": book["subtitle"],
            "author": book["author"],
            "has_cover": book["has_cover"],
            "cover_hash": book["cover_hash"],
            "total_seconds": book["total_seconds"],
        }
        for author_name in _split_book_authors(book["author"] or ""):
            if author_name.lower() == "anonymous":
                continue
            canonical_name = _resolve_author_page_name(author_name, author_canonical_map)
            author_group = author_map.setdefault(canonical_name, {
                "name": canonical_name,
                "book_ids": set(),
                "books": [],
                "reading_days": set(),
                "total_seconds": 0,
                "pen_names": set(),
            })
            if book["id"] not in author_group["book_ids"]:
                author_group["book_ids"].add(book["id"])
                author_group["books"].append(book_entry)
            author_group["reading_days"].update(book["reading_days"])
            author_group["total_seconds"] += book["total_seconds"]
            if author_name != canonical_name:
                author_group["pen_names"].add(author_name)

    authors = [
        {
            "name": name,
            "book_count": len(data["book_ids"]),
            "reading_days": len(data["reading_days"]),
            "total_seconds": data["total_seconds"],
            "total_time": _format_duration(data["total_seconds"]),
            "books": data["books"],
            "pen_names": sorted(data["pen_names"], key=str.lower),
            "has_photo": name in author_photo_info,
            "photo_hash": author_photo_info.get(name, ""),
        }
        for name, data in author_map.items()
    ]

    def _author_sort_key(author: dict):
        if sort == "name":
            return (author["name"].lower(),)
        primary_value = {
            "books": author["book_count"],
            "days": author["reading_days"],
            "time": author["total_seconds"],
        }[sort]
        if order == "desc":
            primary_value = -primary_value
        return (primary_value, author["name"].lower())

    authors.sort(key=_author_sort_key)
    if sort == "name" and order == "desc":
        authors.reverse()

    years_with_authors = sorted(
        year_key
        for year_key, books in yearly_book_activity.items()
        if any(book["reading_days"] for book in books.values())
    )
    prev_year = None
    next_year = None
    if year in years_with_authors:
        idx = years_with_authors.index(year)
        if idx > 0:
            prev_year = years_with_authors[idx - 1]
        if idx < len(years_with_authors) - 1:
            next_year = years_with_authors[idx + 1]

    return render_template(
        "stats_year_authors.html",
        year=year,
        authors=authors,
        sort=sort,
        order=order,
        prev_year=prev_year,
        next_year=next_year,
    )


@app.route("/stats/year/<year>/books")
def stats_year_books(year: str):
    """Display all books/readings finished in a specific year with their covers."""
    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf, lp = _lib_filter(lib_ids)
    lf_b, lp_b = _lib_filter(lib_ids, "b.library_id")
    sort = request.args.get("sort", "date")
    if sort not in ("alpha", "author", "date", "rating"):
        sort = "date"

    year_int = int(year)
    year_start = date(year_int, 1, 1)
    year_end   = date(year_int, 12, 31)
    date_from  = year_start.isoformat()
    date_to    = year_end.isoformat()
    daily_year_data = _build_daily_activity_data(db, lf_b, lp_b, date_from=date_from, date_to=date_to)
    year_reading_days = len(daily_year_data)
    year_pages   = sum(day["pages"]   for day in daily_year_data)
    year_seconds = sum(day["seconds"] for day in daily_year_data)

    finished_readings = db.execute(f"""
        SELECT r.id AS reading_id, r.book_id, r.reading_number,
               b.name, b.subtitle, b.author, b.has_cover, b.cover_hash
        FROM readings r
        JOIN books b ON b.id = r.book_id
        WHERE r.status = 'finished' AND {lf_b}
    """, lp_b).fetchall()

    # Count total readings per book to know when to show reading number
    readings_per_book: dict[str, int] = {}
    for fr in finished_readings:
        readings_per_book[fr["book_id"]] = readings_per_book.get(fr["book_id"], 0) + 1

    reading_bounds = _load_reading_bounds(db, [row["reading_id"] for row in finished_readings])
    rating_avgs = _load_avg_ratings_for_books(db, list({row["book_id"] for row in finished_readings}))

    books_finished = []
    all_finish_years: set[str] = set()
    for fr in finished_readings:
        finish_date = reading_bounds.get(fr["reading_id"], {}).get("end")
        if finish_date:
            finish_yr = finish_date[:4]
            all_finish_years.add(finish_yr)
            if finish_yr == year:
                book_id = fr["book_id"]
                rnum = fr["reading_number"]
                show_rnum = readings_per_book.get(book_id, 1) > 1

                books_finished.append({
                    "id": book_id,
                    "name": fr["name"],
                    "subtitle": fr["subtitle"] or "",
                    "author": fr["author"] or "",
                    "has_cover": bool(fr["has_cover"]),
                    "cover_hash": fr["cover_hash"] or "",
                    "finish_date": finish_date,
                    "rating": rating_avgs.get(book_id) or 0,
                    "reading_number": rnum if show_rnum else None,
                })

    if sort == "alpha":
        books_finished.sort(key=lambda b: b["name"].lower())
    elif sort == "author":
        books_finished.sort(key=lambda b: (b["author"].lower(), b["name"].lower()))
    elif sort == "rating":
        books_finished.sort(key=lambda b: (-b["rating"], b["name"].lower()))
    else:  # date
        books_finished.sort(key=lambda b: b["finish_date"])

    sorted_years = sorted(all_finish_years)
    prev_year = None
    next_year = None
    if year in sorted_years:
        idx = sorted_years.index(year)
        if idx > 0:
            prev_year = sorted_years[idx - 1]
        if idx < len(sorted_years) - 1:
            next_year = sorted_years[idx + 1]

    return render_template("stats_year_books.html", year=year, books=books_finished, sort=sort,
                           prev_year=prev_year, next_year=next_year,
                           year_pages=year_pages, year_seconds=year_seconds,
                           year_reading_days=year_reading_days)


@app.route("/stats/year/<year>/chapters")
def stats_year_chapters(year: str):
    """Display every inferred chapter completion in a specific year."""
    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf_b, lp_b = _lib_filter(lib_ids, "b.library_id")
    chapter_read_events = _load_chapter_read_events(db, lf_b, lp_b)
    chapter_readings = [
        event
        for event in chapter_read_events
        if str(event["completion_date"])[:4] == year
    ]
    chapter_readings.sort(
        key=lambda event: (
            str(event["completion_date"]),
            str(event["book_name"]).casefold(),
            int(event["start_page"]),
            int(event["reading_number"]),
        )
    )

    chapter_years = sorted({
        str(event["completion_date"])[:4]
        for event in chapter_read_events
        if len(str(event["completion_date"])) >= 4
    })
    prev_year = None
    next_year = None
    if year in chapter_years:
        idx = chapter_years.index(year)
        if idx > 0:
            prev_year = chapter_years[idx - 1]
        if idx < len(chapter_years) - 1:
            next_year = chapter_years[idx + 1]

    return render_template(
        "stats_year_chapters.html",
        year=year,
        chapter_readings=chapter_readings,
        prev_year=prev_year,
        next_year=next_year,
    )


@app.route("/stats/year/<year>/bought")
def stats_year_bought(year: str):
    """Display all books bought in a specific year with location, date, and price."""
    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf, lp = _lib_filter(lib_ids)
    sort = request.args.get("sort", "date")
    if sort not in ("alpha", "author", "date", "price"):
        sort = "date"

    rows = db.execute(f"""
        SELECT b.id, b.name, b.subtitle, b.author, b.has_cover, b.cover_hash,
               b.purchase_date, b.purchase_price, b.source_type, b.is_gift,
               s.name AS source_name, s.location AS source_location, s.type AS src_kind
        FROM books b
        LEFT JOIN sources s ON s.id = b.source_id
        WHERE b.purchase_date IS NOT NULL AND b.purchase_date != ''
              AND SUBSTR(b.purchase_date, 1, 4) = ? AND {lf}
    """, (year,) + lp).fetchall()

    books_bought = []
    for row in rows:
        books_bought.append({
            "id": row["id"],
            "name": row["name"],
            "subtitle": row["subtitle"] or "",
            "author": row["author"] or "",
            "has_cover": bool(row["has_cover"]),
            "cover_hash": row["cover_hash"] or "",
            "purchase_date": row["purchase_date"],
            "purchase_price": row["purchase_price"] or "",
            "source_type": row["source_type"] or "",
            "src_kind": row["src_kind"] or "",
            "source_name": row["source_name"] or "",
            "source_location": row["source_location"] or "",
            "is_gift": bool(row["is_gift"]),
        })

    if sort == "alpha":
        books_bought.sort(key=lambda b: b["name"].lower())
    elif sort == "author":
        books_bought.sort(key=lambda b: (b["author"].lower(), b["name"].lower()))
    elif sort == "price":
        def _price_key(b):
            p = b["purchase_price"]
            if not p:
                return (1, 0.0, b["name"].lower())
            # Try to extract numeric price
            import re as _re
            m = _re.search(r"[\d,.]+", p.replace(",", "."))
            return (0, -(float(m.group()) if m else 0.0), b["name"].lower())
        books_bought.sort(key=_price_key)
    else:  # date
        books_bought.sort(key=lambda b: b["purchase_date"])

    # Determine prev/next years with purchases
    all_purchase_years = set()
    for row in db.execute(
        f"SELECT DISTINCT SUBSTR(purchase_date, 1, 4) AS yr FROM books "
        f"WHERE purchase_date IS NOT NULL AND purchase_date != '' AND {lf}", lp
    ).fetchall():
        if row["yr"] and len(row["yr"]) == 4:
            all_purchase_years.add(row["yr"])
    sorted_years = sorted(all_purchase_years)
    prev_year = None
    next_year = None
    if year in sorted_years:
        idx = sorted_years.index(year)
        if idx > 0:
            prev_year = sorted_years[idx - 1]
        if idx < len(sorted_years) - 1:
            next_year = sorted_years[idx + 1]

    return render_template("stats_year_bought.html", year=year, books=books_bought, sort=sort,
                           prev_year=prev_year, next_year=next_year)


# ═══════════════════════════════════════════════════════════════════════════
# Routes – Calendar
# ═══════════════════════════════════════════════════════════════════════════

@app.route("/calendar")
def calendar_view():
    """Calendar views with per-day and all-years activity feeds."""
    import calendar as _cal

    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf, lp = _lib_filter(lib_ids)
    lf_b, lp_b = _lib_filter(lib_ids, "b.library_id")

    today = date.today()
    mode = (request.args.get("mode") or request.cookies.get("librarium_calendar_mode", "month")).strip().lower()
    if mode not in ("month", "year"):
        mode = "month"
    requested_group_by_month = request.args.get("group_by_month")
    if requested_group_by_month is None:
        requested_group_by_month = request.cookies.get("librarium_calendar_group_by_month")
    group_by_month = str(requested_group_by_month or "1").strip().lower() not in ("0", "false", "off", "no")
    requested_cover_size = request.args.get("cover_size")
    if requested_cover_size is None:
        requested_cover_size = request.cookies.get("librarium_calendar_cover_size")
    cover_size = (requested_cover_size or "medium").strip().lower()
    if cover_size not in ("small", "medium", "large", "extra-large"):
        cover_size = "medium"

    # Determine requested month (defaults to current)
    requested_year = request.args.get("year")
    if requested_year is None:
        requested_year = request.cookies.get("librarium_calendar_year")
    requested_month = request.args.get("month")
    if requested_month is None:
        requested_month = request.cookies.get("librarium_calendar_month")
    try:
        year = int(requested_year) if requested_year is not None else today.year
        month = int(requested_month) if requested_month is not None else today.month
        if month < 1 or month > 12:
            raise ValueError
        # Clamp year to a reasonable range
        year = max(2000, min(2099, year))
    except (ValueError, TypeError):
        year, month = today.year, today.month

    # Month boundaries
    first_day = date(year, month, 1)
    last_day_num = _cal.monthrange(year, month)[1]
    last_day = date(year, month, last_day_num)
    date_from = first_day.isoformat()
    date_to = last_day.isoformat()

    if mode == "month":
        # Collect agglutinated events for the month
        events = _collect_activity_events(db, lf, lp, lf_b, lp_b,
                                          date_from=date_from, date_to=date_to)
        # Group by date
        events_by_date: dict[str, list[dict]] = {}
        for ev in events:
            events_by_date.setdefault(ev["date"], []).append(ev)
        for day_events in events_by_date.values():
            day_events.sort(key=lambda ev: (
                0 if (ev.get("pages", 0) or ev.get("seconds", 0) or ev.get("started") or ev.get("finished")) else 1,
                ev.get("book_name", "").casefold(),
            ))

        # Build calendar grid (weeks × 7)
        cal = _cal.Calendar(firstweekday=0)  # Monday start
        weeks: list[list[dict | None]] = []
        for week in cal.monthdatescalendar(year, month):
            row: list[dict | None] = []
            for d in week:
                if d.month != month:
                    row.append(None)  # outside current month
                else:
                    ds = d.isoformat()
                    row.append({
                        "day": d.day,
                        "date": ds,
                        "is_today": d == today,
                        "events": events_by_date.get(ds, []),
                    })
            weeks.append(row)

        # Serialize events_by_date to JSON for the JS detail panel
        _events_json = json.dumps(events_by_date, ensure_ascii=False)
    else:
        weeks = []
        _events_json = "{}"

    # Prev / next month
    if month == 1:
        prev_year, prev_month = year - 1, 12
    else:
        prev_year, prev_month = year, month - 1
    if month == 12:
        next_year, next_month = year + 1, 1
    else:
        next_year, next_month = year, month + 1

    # Available years for the year selector (union of all years with activity)
    avail_years: set[int] = set()
    for row in db.execute(
        "SELECT DISTINCT SUBSTR(s.date, 1, 4) AS yr FROM sessions s "
        f"JOIN books b ON b.id = s.book_id WHERE s.date != '' AND {lf_b}", lp_b
    ).fetchall():
        try:
            avail_years.add(int(row["yr"]))
        except (ValueError, TypeError):
            pass
    for day in _build_daily_activity_data(db, lf_b, lp_b):
        try:
            avail_years.add(int(day["date"][:4]))
        except (ValueError, TypeError):
            pass
    for row in db.execute(
        f"SELECT DISTINCT SUBSTR(purchase_date, 1, 4) AS yr FROM books "
        f"WHERE {lf} AND purchase_date IS NOT NULL AND purchase_date != ''", lp
    ).fetchall():
        try:
            avail_years.add(int(row["yr"]))
        except (ValueError, TypeError):
            pass
    for row in db.execute(
        f"SELECT DISTINCT SUBSTR(borrowed_start, 1, 4) AS yr FROM books "
        f"WHERE {lf} AND borrowed_start IS NOT NULL AND borrowed_start != ''", lp
    ).fetchall():
        try:
            avail_years.add(int(row["yr"]))
        except (ValueError, TypeError):
            pass
    avail_years.add(today.year)
    if year not in avail_years:
        avail_years.add(year)
    available_years = sorted(avail_years, reverse=True)

    requested_year_scope = request.args.get("year_scope")
    if requested_year_scope is None:
        requested_year_scope = request.cookies.get("librarium_calendar_year_scope")
    year_scope = (requested_year_scope or "all").strip().lower()
    if year_scope not in ("current", "five", "all", "range"):
        year_scope = "all"

    def _parse_calendar_year(value: str | None) -> int | None:
        try:
            parsed = int(value) if value is not None else None
        except (ValueError, TypeError):
            return None
        if parsed is None:
            return None
        return max(2000, min(2099, parsed))

    requested_start_year = request.args.get("start_year")
    if requested_start_year is None:
        requested_start_year = request.cookies.get("librarium_calendar_start_year")
    requested_end_year = request.args.get("end_year")
    if requested_end_year is None:
        requested_end_year = request.cookies.get("librarium_calendar_end_year")
    range_start_year = _parse_calendar_year(requested_start_year)
    range_end_year = _parse_calendar_year(requested_end_year)
    if range_start_year is None:
        range_start_year = min(available_years) if available_years else today.year
    if range_end_year is None:
        range_end_year = today.year

    year_filter_options = set(available_years)
    year_filter_options.update(range(today.year - 4, today.year + 1))
    year_filter_options.add(range_start_year)
    year_filter_options.add(range_end_year)
    year_filter_options = sorted(year_filter_options, reverse=True)

    if year_scope == "current":
        display_years = [today.year]
    elif year_scope == "five":
        display_years = list(range(today.year, today.year - 5, -1))
    elif year_scope == "range":
        range_low = min(range_start_year, range_end_year)
        range_high = max(range_start_year, range_end_year)
        display_years = list(range(range_high, range_low - 1, -1))
    else:
        display_years = available_years

    year_rows: list[dict] = []
    _period_events_json = "{}"
    _year_events_json = "{}"
    if mode == "year":
        all_events = _collect_activity_events(db, lf, lp, lf_b, lp_b)
        events_by_period: dict[str, list[dict]] = {}
        books_by_period: dict[str, dict[str, dict]] = {}
        for ev in all_events:
            if not (ev.get("pages", 0) or ev.get("seconds", 0) or ev.get("started") or ev.get("finished")):
                continue
            period_key = (ev.get("date") or "")[:7]
            if len(period_key) != 7:
                continue
            events_by_period.setdefault(period_key, []).append(ev)
            period_books = books_by_period.setdefault(period_key, {})
            if ev["book_id"] not in period_books:
                period_books[ev["book_id"]] = {
                    "book_id": ev["book_id"],
                    "book_name": ev["book_name"],
                    "has_cover": ev["has_cover"],
                    "cover_hash": ev["cover_hash"],
                    "first_reading_date": ev["date"],
                }
            elif ev["date"] < period_books[ev["book_id"]]["first_reading_date"]:
                period_books[ev["book_id"]]["first_reading_date"] = ev["date"]

        events_by_year: dict[str, list[dict]] = {}
        for period_key, period_events in events_by_period.items():
            events_by_year.setdefault(period_key[:4], []).extend(period_events)

        for row_year in display_years:
            cells = []
            year_books: dict[str, dict] = {}
            year_events: list[dict] = []
            for row_month in range(1, 13):
                period_key = f"{row_year:04d}-{row_month:02d}"
                period_events = events_by_period.get(period_key, [])
                period_books = books_by_period.get(period_key, {})
                year_events.extend(period_events)
                for book_id, book in period_books.items():
                    existing_book = year_books.get(book_id)
                    if existing_book is None or book["first_reading_date"] < existing_book["first_reading_date"]:
                        year_books[book_id] = book
                cells.append({
                    "key": period_key,
                    "month": row_month,
                    "is_today": row_year == today.year and row_month == today.month,
                    "events": period_events,
                    "books": sorted(
                        period_books.values(),
                        key=lambda book: (book["first_reading_date"], book["book_name"].casefold()),
                    ),
                })
            year_rows.append({
                "year": row_year,
                "cells": cells,
                "events": year_events,
                "books": sorted(
                    year_books.values(),
                    key=lambda book: (book["first_reading_date"], book["book_name"].casefold()),
                ),
            })

        _period_events_json = json.dumps(events_by_period, ensure_ascii=False)
        _year_events_json = json.dumps(events_by_year, ensure_ascii=False)

    response = make_response(render_template(
        "calendar.html",
        mode=mode,
        year=year,
        month=month,
        month_name=first_day.strftime("%B"),
        weeks=weeks,
        today_str=today.isoformat(),
        today_year=today.year,
        today_month=today.month,
        prev_year=prev_year, prev_month=prev_month,
        next_year=next_year, next_month=next_month,
        _events_json=_events_json,
        _period_events_json=_period_events_json,
        _year_events_json=_year_events_json,
        available_years=available_years,
        year_filter_options=year_filter_options,
        year_scope=year_scope,
        range_start_year=range_start_year,
        range_end_year=range_end_year,
        group_by_month=group_by_month,
        cover_size=cover_size,
        year_rows=year_rows,
    ))
    calendar_cookie_age = 365 * 24 * 3600
    response.set_cookie("librarium_calendar_mode", mode, max_age=calendar_cookie_age, samesite="Lax")
    response.set_cookie("librarium_calendar_year", str(year), max_age=calendar_cookie_age, samesite="Lax")
    response.set_cookie("librarium_calendar_month", str(month), max_age=calendar_cookie_age, samesite="Lax")
    response.set_cookie("librarium_calendar_year_scope", year_scope, max_age=calendar_cookie_age, samesite="Lax")
    response.set_cookie("librarium_calendar_start_year", str(range_start_year), max_age=calendar_cookie_age, samesite="Lax")
    response.set_cookie("librarium_calendar_end_year", str(range_end_year), max_age=calendar_cookie_age, samesite="Lax")
    response.set_cookie("librarium_calendar_group_by_month", "1" if group_by_month else "0",
                       max_age=calendar_cookie_age, samesite="Lax")
    response.set_cookie("librarium_calendar_cover_size", cover_size,
                       max_age=calendar_cookie_age, samesite="Lax")
    return response


# ═══════════════════════════════════════════════════════════════════════════
# Routes – Activity
# ═══════════════════════════════════════════════════════════════════════════

@app.route("/activity")
def activity():
    """Activity dashboard – reading habits, trends, and streaks."""
    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf, lp = _lib_filter(lib_ids)
    lf_b, lp_b = _lib_filter(lib_ids, "b.library_id")

    daily_data = _build_daily_activity_data(db, lf_b, lp_b)

    # 3. Book activity by date (for "active books in period")
    session_book_dates: list[dict] = []
    seen_book_dates: set[tuple[str, str]] = set()
    for row in db.execute(
        "SELECT DISTINCT s.date, s.book_id FROM sessions s "
        f"JOIN books b ON b.id = s.book_id WHERE s.date != '' AND {lf_b}", lp_b
    ).fetchall():
        key = (row["date"], row["book_id"])
        if key not in seen_book_dates:
            seen_book_dates.add(key)
            session_book_dates.append({"date": row["date"], "book_id": row["book_id"]})
    for row in db.execute(
        "SELECT p.start_date, p.end_date, p.book_id "
        "FROM periods p JOIN books b ON b.id = p.book_id "
        f"WHERE p.start_date != '' AND {lf_b} "
        "AND (p.pages > 0 OR COALESCE(p.duration_seconds, 0) > 0 OR p.progress_pct IS NOT NULL)",
        lp_b,
    ).fetchall():
        for day_str in _iter_date_span(row["start_date"], row["end_date"]):
            key = (day_str, row["book_id"])
            if key not in seen_book_dates:
                seen_book_dates.add(key)
                session_book_dates.append({"date": day_str, "book_id": row["book_id"]})

    # 4. Book lookup (id → {name, has_cover})
    all_books: dict[str, dict] = {}
    for row in db.execute(f"SELECT id, name, has_cover, cover_hash FROM books WHERE {lf}", lp).fetchall():
        all_books[row["id"]] = {"name": row["name"], "has_cover": bool(row["has_cover"]), "cover_hash": row["cover_hash"] or ""}

    return render_template(
        "activity.html",
        daily_data=daily_data,
        session_book_dates=session_book_dates,
        all_books=all_books,
    )


# ═══════════════════════════════════════════════════════════════════════════
# Routes – Authors
# ═══════════════════════════════════════════════════════════════════════════

@app.route("/authors")
def authors_list():
    """Display canonical authors with book counts aggregated across pen names."""
    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf, lp = _lib_filter(lib_ids)
    rows = db.execute(f"SELECT id, name, author, has_cover, cover_hash, status FROM books WHERE {lf}", lp).fetchall()
    author_canonical_map = _get_author_canonical_map(db)

    # Build a map of author names that have photos → photo_hash
    author_photo_info: dict[str, str] = {}
    for ar in db.execute("SELECT name, photo_hash FROM authors WHERE has_photo = 1").fetchall():
        author_photo_info[ar["name"]] = ar["photo_hash"] or ""

    lf_b, lp_b = _lib_filter(lib_ids, "b.library_id")
    book_session_totals = _load_book_session_totals(db, lf_b, lp_b)
    finished_book_ids = {
        row["book_id"]
        for row in db.execute(
            f"SELECT DISTINCT r.book_id FROM readings r JOIN books b ON b.id = r.book_id "
            f"WHERE r.status = 'finished' AND {lf_b}", lp_b
        ).fetchall()
    }
    book_read_stats: dict[str, dict[str, int]] = {}
    for row in rows:
        session_totals = book_session_totals.get(row["id"], {})
        book_read_stats[row["id"]] = {
            "books_read": 1 if row["id"] in finished_book_ids else 0,
            "time_read_seconds": session_totals.get("seconds", 0),
        }

    for period in db.execute(
        f"SELECT p.book_id, p.pages, p.duration_seconds, b.format "
        f"FROM periods p JOIN books b ON b.id = p.book_id WHERE {lf_b}", lp_b
    ).fetchall():
        stats = book_read_stats.get(period["book_id"])
        if stats is None:
            continue
        session_totals = book_session_totals.get(period["book_id"], {})
        stats["time_read_seconds"] += _estimate_period_seconds(
            period_pages=period["pages"] or 0,
            explicit_period_seconds=period["duration_seconds"] or 0,
            is_pct_format=(period["format"] or "paper") in ("audiobook", "ebook"),
            session_pages=session_totals.get("pages", 0),
            session_seconds=session_totals.get("seconds", 0),
            fallback_pages=session_totals.get("pages", 0),
            fallback_seconds=session_totals.get("seconds", 0),
        )

    author_map: dict[str, dict] = {}
    for r in rows:
        book_entry = {
            "id": r["id"],
            "name": r["name"],
            "has_cover": bool(r["has_cover"]),
            "cover_hash": r["cover_hash"] or "",
            "status": r["status"],
        }
        for author in _split_book_authors(r["author"] or ""):
            if author.lower() == "anonymous":
                continue
            canonical_name = _resolve_author_page_name(author, author_canonical_map)
            author_group = author_map.setdefault(canonical_name, {
                "books": [],
                "book_ids": set(),
                "pen_names": set(),
                "books_read": 0,
                "time_read_seconds": 0,
            })
            if r["id"] not in author_group["book_ids"]:
                author_group["books"].append(book_entry)
                author_group["book_ids"].add(r["id"])
                stats = book_read_stats[r["id"]]
                author_group["books_read"] += stats["books_read"]
                author_group["time_read_seconds"] += stats["time_read_seconds"]
            if author != canonical_name:
                author_group["pen_names"].add(author)

    sort = request.args.get("sort", "name")
    authors = [
        {
            "name": name,
            "books": data["books"],
            "book_count": len(data["books"]),
            "books_read": data["books_read"],
            "time_read_seconds": data["time_read_seconds"],
            "time_read": _format_duration(data["time_read_seconds"]),
            "pen_names": sorted(data["pen_names"], key=str.lower),
            "has_photo": name in author_photo_info,
            "photo_hash": author_photo_info.get(name, ""),
        }
        for name, data in author_map.items()
    ]
    if sort == "books":
        authors.sort(key=lambda a: (-a["book_count"], a["name"].lower()))
    elif sort == "books_read":
        authors.sort(key=lambda a: (-a["books_read"], a["name"].lower()))
    elif sort == "time_read":
        authors.sort(key=lambda a: (-a["time_read_seconds"], a["name"].lower()))
    else:
        authors.sort(key=lambda a: a["name"].lower())
    return render_template("authors.html", authors=authors, sort=sort)


@app.route("/authors/<path:author_name>")
def author_detail(author_name: str):
    """Display all books by a canonical author, including pen-name books."""
    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf, lp = _lib_filter(lib_ids)
    author_canonical_map = _get_author_canonical_map(db)
    canonical_author = _resolve_author_page_name(author_name, author_canonical_map)
    if canonical_author != author_name:
        return redirect(url_for("author_detail", author_name=canonical_author, **request.args.to_dict()))

    show_editions = request.args.get("show_editions") or request.cookies.get("librarium_author_show_editions", "0")
    edition_filter = " AND (work_id IS NULL OR is_primary_edition = 1)" if show_editions != "1" else ""
    rows = db.execute(
        "SELECT id, name, subtitle, author, has_cover, cover_hash, status, original_publication_date "
        f"FROM books WHERE {lf}{edition_filter}", lp
    ).fetchall()

    sort = request.args.get("sort", "date")  # date = original publication date

    books = []
    for r in rows:
        matched_author = None
        for candidate in _split_book_authors(r["author"] or ""):
            if _resolve_author_page_name(candidate, author_canonical_map) == canonical_author:
                matched_author = candidate
                break
        if not matched_author:
            continue
        ratings = _load_ratings(r["id"])
        avg = _calc_avg_rating(ratings)
        books.append({
            "id": r["id"],
            "name": r["name"],
            "subtitle": r["subtitle"] or "",
            "has_cover": bool(r["has_cover"]),
            "cover_hash": r["cover_hash"] or "",
            "status": r["status"],
            "original_publication_date": r["original_publication_date"] or "",
            "rating": avg or 0,
            "matched_author": matched_author,
        })

    if sort == "alpha":
        books.sort(key=lambda b: b["name"].lower())
    elif sort == "rating":
        books.sort(key=lambda b: (-b["rating"], b["name"].lower()))
    else:  # "date" – original publication date
        books.sort(key=lambda b: (b["original_publication_date"] or "9999", b["name"].lower()))

    # Load author metadata (if exists)
    author_row = db.execute("SELECT * FROM authors WHERE name = ?", (canonical_author,)).fetchone()
    author_info = dict(author_row) if author_row else {
        "name": canonical_author, "has_photo": 0, "photo_hash": "", "birth_date": "",
        "birth_place": "", "death_date": "", "death_place": "", "biography": "",
        "gender": "unknown",
        "canonical_author": "",
    }
    pen_names = _get_author_pen_names(canonical_author, author_canonical_map)

    # Load all quotes from this author's books
    book_ids = [b["id"] for b in books]
    author_quotes = []
    if book_ids:
        ph = ",".join("?" * len(book_ids))
        author_quotes = [dict(r) for r in db.execute(
            f"SELECT q.text, q.page, b.name AS book_name, b.id AS book_id, b.language "
            f"FROM quotes q JOIN books b ON b.id = q.book_id "
            f"WHERE q.book_id IN ({ph}) ORDER BY RANDOM()",
            book_ids,
        ).fetchall()]

    resp = make_response(render_template("author_detail.html", author=canonical_author,
                           books=books, author_info=author_info, sort=sort,
                           show_editions=show_editions, author_quotes=author_quotes,
                           pen_names=pen_names))
    resp.set_cookie("librarium_author_show_editions", show_editions, max_age=365*24*3600, samesite="Lax")
    return resp


@app.route("/author_photo/<path:author_name>")
def author_photo(author_name: str):
    """Serve the author's photo from the filesystem (or legacy DB BLOB)."""
    db = get_db()

    row = db.execute("SELECT photo_hash FROM authors WHERE name = ? AND has_photo = 1",
                     (author_name,)).fetchone()
    if not row:
        abort(404)
    photo_hash = row["photo_hash"] or ""

    etag_from_client = request.headers.get("If-None-Match", "").strip(' "')
    if etag_from_client and photo_hash == etag_from_client:
        resp = make_response("", 304)
        resp.headers["ETag"] = f'"{photo_hash}"'
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp

    # Serve from filesystem
    img_path = _author_photo_path(author_name)
    if img_path.exists():
        resp = make_response(img_path.read_bytes())
        resp.headers["Content-Type"] = "image/webp"
        resp.headers["ETag"] = f'"{photo_hash}"'
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp

    # Fallback: legacy BLOB still in DB (not yet migrated)
    blob_row = db.execute("SELECT photo FROM authors WHERE name = ?", (author_name,)).fetchone()
    if blob_row and blob_row["photo"]:
        resp = make_response(blob_row["photo"])
        resp.headers["Content-Type"] = "image/jpeg"
        resp.headers["ETag"] = f'"{photo_hash}"'
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp

    abort(404)


@app.route("/author_photo_thumb/<path:author_name>")
def author_photo_thumb(author_name: str):
    """Serve a thumbnail of the author's photo from the database."""
    db = get_db()

    row = db.execute(
        "SELECT photo_thumb, photo_hash FROM authors WHERE name = ? AND has_photo = 1",
        (author_name,)
    ).fetchone()
    if not row:
        abort(404)

    photo_hash = row["photo_hash"] or ""
    etag_from_client = request.headers.get("If-None-Match", "").strip(' "')
    if etag_from_client and photo_hash == etag_from_client:
        resp = make_response("", 304)
        resp.headers["ETag"] = f'"{photo_hash}"'
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp

    if not row["photo_thumb"]:
        abort(404)

    resp = make_response(row["photo_thumb"])
    resp.headers["Content-Type"] = "image/jpeg"
    resp.headers["ETag"] = f'"{photo_hash}"'
    resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return resp


@app.route("/authors/<path:author_name>/edit", methods=["GET", "POST"])
def edit_author(author_name: str):
    """Edit author metadata and pen-name relationships."""
    db = get_db()

    # Ensure author row exists
    author_row = db.execute("SELECT * FROM authors WHERE name = ?", (author_name,)).fetchone()
    if not author_row:
        # Auto-create a skeleton row
        db.execute("INSERT INTO authors (name) VALUES (?)", (author_name,))
        db.commit()
        author_row = db.execute("SELECT * FROM authors WHERE name = ?", (author_name,)).fetchone()

    author_info = dict(author_row)
    author_info.setdefault("canonical_author", "")
    author_canonical_map = _get_author_canonical_map(db)
    pen_names = _get_author_pen_names(author_name, author_canonical_map)

    if request.method == "POST":
        author_info["birth_date"] = request.form.get("birth_date", "").strip()
        author_info["birth_place"] = request.form.get("birth_place", "").strip()
        author_info["death_date"] = request.form.get("death_date", "").strip()
        author_info["death_place"] = request.form.get("death_place", "").strip()
        author_info["biography"] = sanitize_html(request.form.get("biography", "").strip())
        author_info["gender"] = request.form.get("gender", "unknown").strip()
        canonical_author = request.form.get("canonical_author", "").strip()
        if canonical_author == author_name:
            canonical_author = ""
        if canonical_author:
            resolved_canonical = _resolve_author_page_name(canonical_author, author_canonical_map)
            if resolved_canonical == author_name:
                flash("A pen name cannot point to itself or create a loop.", "error")
                author_info["canonical_author"] = canonical_author
                return render_template("edit_author.html", author_name=author_name,
                                       author_info=author_info, pen_names=pen_names)
            canonical_author = resolved_canonical
            if not db.execute("SELECT 1 FROM authors WHERE name = ?", (canonical_author,)).fetchone():
                db.execute("INSERT INTO authors (name) VALUES (?)", (canonical_author,))
        author_info["canonical_author"] = canonical_author

        db.execute("""
            UPDATE authors SET
                birth_date=?, birth_place=?, death_date=?, death_place=?, biography=?, gender=?, canonical_author=?
            WHERE name=?
        """, (
            author_info["birth_date"], author_info["birth_place"],
            author_info["death_date"], author_info["death_place"],
            author_info["biography"], author_info["gender"], author_info["canonical_author"], author_name,
        ))

        if author_info["canonical_author"]:
            db.execute(
                "UPDATE authors SET canonical_author = '' WHERE canonical_author = ? AND name != ?",
                (author_name, author_name),
            )
        else:
            requested_pen_names = _parse_pen_name_list(request.form.get("pen_names", ""))
            requested_pen_names = [name for name in requested_pen_names if name != author_name]
            existing_pen_rows = db.execute(
                "SELECT name FROM authors WHERE canonical_author = ? AND name != ?",
                (author_name, author_name),
            ).fetchall()
            existing_pen_names = {row["name"] for row in existing_pen_rows}

            for name in sorted(existing_pen_names - set(requested_pen_names)):
                db.execute("UPDATE authors SET canonical_author = '' WHERE name = ?", (name,))

            for name in requested_pen_names:
                if not db.execute("SELECT 1 FROM authors WHERE name = ?", (name,)).fetchone():
                    db.execute("INSERT INTO authors (name) VALUES (?)", (name,))
                db.execute("UPDATE authors SET canonical_author = ? WHERE name = ?", (author_name, name))

        db.commit()

        # Handle photo upload
        photo_file = request.files.get("photo")
        if photo_file and photo_file.filename:
            photo_blob = photo_file.read()
            photo_hash = hashlib.md5(photo_blob).hexdigest()[:12]
            photo_thumb = _generate_thumbnail(photo_blob)
            db.execute("UPDATE authors SET has_photo = 1, photo_hash = ?, photo_thumb = ? WHERE name = ?",
                       (photo_hash, photo_thumb, author_name))
            db.commit()
            _save_image_file(_author_photo_path(author_name), photo_blob)

        # Handle photo removal
        if request.form.get("remove_photo") == "1":
            db.execute("UPDATE authors SET has_photo = 0, photo_hash = '', photo_thumb = NULL WHERE name = ?",
                       (author_name,))
            db.commit()
            _delete_image_file(_author_photo_path(author_name))

        flash("Author details updated.", "success")
        return redirect(url_for("author_detail", author_name=author_info["canonical_author"] or author_name))

    return render_template("edit_author.html", author_name=author_name,
                           author_info=author_info, pen_names=pen_names)


# ═══════════════════════════════════════════════════════════════════════════
# Routes – Series
# ═══════════════════════════════════════════════════════════════════════════

@app.route("/series")
def series_list():
    """Display all series in the current library."""
    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf, lp = _lib_filter(lib_ids)
    lf_b, lp_b = _lib_filter(lib_ids, "b.library_id")
    lf_s, lp_s = _lib_filter(lib_ids, "s.library_id")

    rows = db.execute(f"""
        SELECT s.id, s.name,
               COUNT(CASE WHEN b.work_id IS NULL OR b.is_primary_edition = 1 THEN 1 END) AS book_count
        FROM series s
        LEFT JOIN book_series bs ON bs.series_id = s.id
        LEFT JOIN books b ON b.id = bs.book_id
        WHERE {lf_s}
        GROUP BY s.id
        ORDER BY s.name COLLATE NOCASE
    """, lp_s).fetchall()

    # Batch-fetch covers for all series in one query (avoids N+1)
    series_ids = [r["id"] for r in rows]
    covers_by_series: dict[int, list] = {sid: [] for sid in series_ids}
    if series_ids:
        placeholders = ",".join("?" * len(series_ids))
        cover_rows = db.execute(f"""
            SELECT series_id, book_id, cover_hash FROM (
                SELECT bs.series_id, b.id AS book_id, b.cover_hash,
                       ROW_NUMBER() OVER (
                           PARTITION BY bs.series_id
                           ORDER BY CAST(bs.series_index AS REAL) ASC,
                                    COALESCE(NULLIF(b.original_publication_date, ''), '9999') ASC
                       ) AS rn
                FROM books b
                JOIN book_series bs ON bs.book_id = b.id
                WHERE bs.series_id IN ({placeholders}) AND b.has_cover = 1
                  AND (b.work_id IS NULL OR b.is_primary_edition = 1)
            ) WHERE rn <= 10
        """, series_ids).fetchall()
        for cr in cover_rows:
            covers_by_series[cr["series_id"]].append(
                {"id": cr["book_id"], "cover_hash": cr["cover_hash"] or ""}
            )

    series = []
    for r in rows:
        series.append({
            "id": r["id"],
            "name": r["name"],
            "book_count": r["book_count"],
            "covers": covers_by_series[r["id"]],
        })

    sort = request.args.get("sort", "name")
    if sort == "books":
        series.sort(key=lambda s: (-s["book_count"], s["name"].lower()))
    else:
        series.sort(key=lambda s: s["name"].lower())

    return render_template("series.html", series=series, sort=sort)


@app.route("/series/<int:series_id>")
def series_detail(series_id: int):
    """Display all books in a series, ordered by series index."""
    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf, lp = _lib_filter(lib_ids)
    lf_b, lp_b = _lib_filter(lib_ids, "b.library_id")

    series_row = db.execute(
        f"SELECT * FROM series WHERE id = ? AND {lf}", (series_id,) + lp
    ).fetchone()
    if not series_row:
        abort(404)
    series_info = dict(series_row)

    rows = db.execute(f"""
        SELECT b.id, b.name, b.subtitle, b.author, b.has_cover, b.cover_hash, b.status,
               b.original_publication_date, bs.series_index
        FROM books b
        JOIN book_series bs ON bs.book_id = b.id
        WHERE bs.series_id = ? AND {lf_b}
              AND (b.work_id IS NULL OR b.is_primary_edition = 1)
    """, (series_id,) + lp_b).fetchall()

    books = []
    for r in rows:
        ratings = _load_ratings(r["id"])
        avg = _calc_avg_rating(ratings)
        idx_raw = (r["series_index"] or "").strip()
        try:
            idx_num = float(idx_raw) if idx_raw else None
        except (ValueError, TypeError):
            idx_num = None
        books.append({
            "id": r["id"],
            "name": r["name"],
            "subtitle": r["subtitle"] or "",
            "author": r["author"] or "",
            "has_cover": bool(r["has_cover"]),
            "cover_hash": r["cover_hash"] or "",
            "status": r["status"],
            "original_publication_date": r["original_publication_date"] or "",
            "series_index": idx_raw,
            "series_index_num": idx_num,
            "rating": avg or 0,
        })

    # Sort: books with numeric index first (by index), then books without index (by original_publication_date)
    indexed = [b for b in books if b["series_index_num"] is not None]
    unindexed = [b for b in books if b["series_index_num"] is None]
    indexed.sort(key=lambda b: b["series_index_num"])
    unindexed.sort(key=lambda b: (b["original_publication_date"] or "9999", b["name"].lower()))
    books = indexed + unindexed

    series_chapters = []
    for book in books:
        chapters, _ = _load_chapters(db, book["id"])
        for chapter in chapters:
            series_chapters.append({
                **chapter,
                "volume_id": book["id"],
                "volume_name": book["name"],
                "volume_index": book["series_index"],
                "reading_count": chapter["reading_count"],
                "reading_completion_dates": chapter["completion_dates"],
            })

    return render_template(
        "series_detail.html",
        series=series_info,
        books=books,
        series_chapters=series_chapters,
    )


@app.route("/series/<int:series_id>/rename", methods=["POST"])
def rename_series(series_id: int):
    """Rename a series."""
    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf, lp = _lib_filter(lib_ids)
    lf_b, lp_b = _lib_filter(lib_ids, "b.library_id")
    new_name = request.form.get("name", "").strip()
    if not new_name:
        flash("Series name cannot be empty.", "error")
        return redirect(url_for("series_detail", series_id=series_id))
    db.execute(f"UPDATE series SET name = ? WHERE id = ? AND {lf}",
               (new_name, series_id) + lp)
    db.commit()
    flash("Series renamed.", "success")
    return redirect(url_for("series_detail", series_id=series_id))


@app.route("/series/<int:series_id>/delete", methods=["POST"])
def delete_series(series_id: int):
    """Delete a series (unlinks books but doesn't delete them)."""
    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf, lp = _lib_filter(lib_ids)
    lf_b, lp_b = _lib_filter(lib_ids, "b.library_id")
    db.execute(f"""
        DELETE FROM book_series WHERE series_id = ? AND book_id IN (
            SELECT id FROM books WHERE {lf}
        )
    """, (series_id,) + lp)
    db.execute(f"DELETE FROM series WHERE id = ? AND {lf}", (series_id,) + lp)
    db.commit()
    flash("Series deleted.", "success")
    return redirect(url_for("series_list"))


# ═══════════════════════════════════════════════════════════════════════════
# Routes – Editions
# ═══════════════════════════════════════════════════════════════════════════

@app.route("/book/<book_id>/link-edition", methods=["POST"])
def link_edition(book_id: str):
    """Link an existing book as another edition of the same work."""
    db = get_db()
    book = db.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
    if not book:
        abort(404)
    target_id = request.form.get("target_book_id", "").strip()
    if not target_id or target_id == book_id:
        flash("Invalid target book.", "error")
        return redirect(url_for("book_detail", book_id=book_id))
    target = db.execute("SELECT * FROM books WHERE id = ?", (target_id,)).fetchone()
    if not target:
        flash("Target book not found.", "error")
        return redirect(url_for("book_detail", book_id=book_id))

    source_work_ids = [book["work_id"], target["work_id"]]

    # Determine or create work_id
    work_id = book["work_id"] or target["work_id"]
    if not work_id:
        # Neither book is part of a work yet. Use the current book id as work_id.
        work_id = book_id

    # Assign work_id to both books. Current book is primary if it was standalone.
    db.execute("UPDATE books SET work_id = ?, is_primary_edition = 1 WHERE id = ?", (work_id, book_id))
    db.execute("UPDATE books SET work_id = ?, is_primary_edition = 0 WHERE id = ?", (work_id, target_id))
    # If the target already had other editions, absorb them too
    if target["work_id"] and target["work_id"] != work_id:
        db.execute("UPDATE books SET work_id = ? WHERE work_id = ?", (work_id, target["work_id"]))
    _merge_work_taxonomy(db, work_id, source_work_ids)
    db.commit()
    flash("Books linked as editions of the same work.", "success")
    return redirect(url_for("book_detail", book_id=book_id))


@app.route("/book/<book_id>/unlink-edition", methods=["POST"])
def unlink_edition(book_id: str):
    """Remove a book from an edition group, making it standalone again."""
    db = get_db()
    book = db.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
    if not book or not book["work_id"]:
        abort(404)

    work_id = book["work_id"]
    was_primary = bool(book["is_primary_edition"])
    _merge_work_taxonomy(db, work_id)
    shared_taxonomy = _get_work_taxonomy(db, work_id) or {
        field: "" for field in TAXONOMY_FIELD_NAMES
    }

    # Make this book standalone
    db.execute("UPDATE books SET work_id = NULL, is_primary_edition = 1 WHERE id = ?", (book_id,))

    # If this was the primary, promote another edition
    if was_primary:
        remaining = db.execute(
            "SELECT id FROM books WHERE work_id = ? ORDER BY name COLLATE NOCASE LIMIT 1",
            (work_id,),
        ).fetchone()
        if remaining:
            db.execute("UPDATE books SET is_primary_edition = 1 WHERE id = ?", (remaining["id"],))

    # If only one edition remains in the group, dissolve the group
    remaining_count = db.execute(
        "SELECT COUNT(*) AS c FROM books WHERE work_id = ?", (work_id,)
    ).fetchone()["c"]
    if remaining_count == 1:
        remaining = db.execute(
            "SELECT id FROM books WHERE work_id = ? LIMIT 1", (work_id,)
        ).fetchone()
        db.execute(
            "UPDATE books SET work_id = NULL, is_primary_edition = 1 WHERE work_id = ?",
            (work_id,),
        )
        if remaining:
            _set_book_taxonomy(db, remaining["id"], shared_taxonomy)
        db.execute("DELETE FROM work_taxonomy WHERE work_id = ?", (work_id,))
    elif remaining_count > 1:
        _set_book_taxonomy(db, book_id, shared_taxonomy)
    else:
        db.execute("DELETE FROM work_taxonomy WHERE work_id = ?", (work_id,))
    if remaining_count == 1:
        _set_book_taxonomy(db, book_id, shared_taxonomy)

    db.commit()
    flash("Book unlinked from edition group.", "success")
    return redirect(url_for("book_detail", book_id=book_id))


@app.route("/book/<book_id>/set-primary-edition", methods=["POST"])
def set_primary_edition(book_id: str):
    """Set this edition as the primary edition for its work."""
    db = get_db()
    book = db.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
    if not book or not book["work_id"]:
        abort(404)
    work_id = book["work_id"]
    db.execute("UPDATE books SET is_primary_edition = 0 WHERE work_id = ?", (work_id,))
    db.execute("UPDATE books SET is_primary_edition = 1 WHERE id = ?", (book_id,))
    db.commit()
    flash("Primary edition updated.", "success")
    return redirect(url_for("book_detail", book_id=book_id))


# ═══════════════════════════════════════════════════════════════════════════
# Routes – Book detail
# ═══════════════════════════════════════════════════════════════════════════

@app.route("/book/<book_id>")
def book_detail(book_id: str):
    db = get_db()
    book = db.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
    if not book:
        abort(404)

    # Build an info dict that the template accesses via info.get(...)
    info = _apply_work_taxonomy(db, book)
    lib_ids = _get_selected_library_ids()
    lf, lp = _lib_filter(lib_ids)
    taxonomy_columns = ", ".join(TAXONOMY_FIELD_NAMES)
    taxonomy_books = _apply_work_taxonomy_to_books(
        db,
        db.execute(
            f"SELECT id, name, work_id, {taxonomy_columns} FROM books "
            f"WHERE {lf} AND (work_id IS NULL OR is_primary_edition = 1)",
            lp,
        ).fetchall(),
    )
    taxonomy_counts, _ = _build_taxonomy_audit(taxonomy_books)

    # ── Load all readings ──
    readings_rows = db.execute(
        "SELECT id, reading_number, status, notes FROM readings "
        "WHERE book_id = ? ORDER BY reading_number",
        (book_id,),
    ).fetchall()
    # Ensure at least one reading exists
    if not readings_rows:
        _get_current_reading_id(db, book_id)
        readings_rows = db.execute(
            "SELECT id, reading_number, status, notes FROM readings "
            "WHERE book_id = ? ORDER BY reading_number",
            (book_id,),
        ).fetchall()

    current_reading = readings_rows[-1]  # default: latest reading
    current_reading_id = current_reading["id"]

    # Allow selecting a specific reading via query param
    selected_reading_num = request.args.get("reading", "")
    if selected_reading_num:
        for rr in readings_rows:
            if str(rr["reading_number"]) == selected_reading_num:
                current_reading = rr
                current_reading_id = rr["id"]
                break

    # ── Load ALL sessions (with reading_id) ──
    sessions_rows = db.execute(
        "SELECT id, date, pages, duration_seconds, reading_id, progress_pct, start_page, end_page "
        "FROM sessions WHERE book_id = ? ORDER BY id",
        (book_id,),
    ).fetchall()
    book_fmt = info.get("format", "paper") or "paper"
    is_pct_format = book_fmt in ("audiobook", "ebook")
    starting_page = info.get("starting_page", 0) or 0
    total_book_pages = info.get("pages", 0) or 0
    effective_pages = total_book_pages - starting_page if starting_page > 0 else total_book_pages
    audiobook_total_seconds = info.get("total_time_seconds", 0) or 0
    all_sessions_data = []
    fallback_pages_by_reading: dict[int | None, int] = {}
    for sr in sessions_rows:
        reading_pages = fallback_pages_by_reading.get(sr["reading_id"], 0)
        fallback_start_page = max(1, starting_page + reading_pages)
        session_start_page = sr["start_page"]
        session_end_page = sr["end_page"]
        if not is_pct_format:
            session_start_page = session_start_page or fallback_start_page
            session_end_page = session_end_page or session_start_page + (sr["pages"] or 0)
            fallback_pages_by_reading[sr["reading_id"]] = reading_pages + (sr["pages"] or 0)
        all_sessions_data.append({
            "id": sr["id"],
            "date": sr["date"],
            "pages": sr["pages"],
            "duration_seconds": sr["duration_seconds"],
            "duration_display": _format_duration(sr["duration_seconds"]),
            "reading_id": sr["reading_id"],
            "progress_pct": sr["progress_pct"],
            "start_page": session_start_page,
            "end_page": session_end_page,
        })

    session_progress_totals: dict[int | None, int] = {}
    if book_fmt == "audiobook":
        for session in all_sessions_data:
            reading_id = session["reading_id"]
            cumulative_seconds = session_progress_totals.get(reading_id, 0) + (session["duration_seconds"] or 0)
            session_progress_totals[reading_id] = cumulative_seconds
            session["progress_pct"] = (
                min(cumulative_seconds / audiobook_total_seconds * 100, 100.0)
                if audiobook_total_seconds > 0 else None
            )
    elif not is_pct_format:
        for session in all_sessions_data:
            reading_id = session["reading_id"]
            cumulative_pages = session_progress_totals.get(reading_id, 0) + (session["pages"] or 0)
            session_progress_totals[reading_id] = cumulative_pages
            session["progress_pct"] = (
                min(cumulative_pages / effective_pages * 100, 100.0)
                if effective_pages > 0 else None
            )

    # ── Load ALL periods (with reading_id) ──
    periods_rows = db.execute(
        "SELECT id, start_date, end_date, pages, note, reading_id, progress_pct, duration_seconds "
        "FROM periods WHERE book_id = ? ORDER BY id",
        (book_id,),
    ).fetchall()
    all_periods_data = [dict(pr) for pr in periods_rows]

    for session in all_sessions_data:
        duration_seconds = session["duration_seconds"] or 0
        session_pages = session["pages"] or 0
        session["pace_pages_per_hour"] = (
            session_pages / (duration_seconds / 3600)
            if duration_seconds > 0 and not is_pct_format else 0.0
        )

    reading_session_totals: dict[int, dict[str, int]] = {}
    book_session_totals = {"pages": 0, "seconds": 0}
    for session in all_sessions_data:
        rid = session["reading_id"]
        reading_session_totals.setdefault(rid, {"pages": 0, "seconds": 0})
        reading_session_totals[rid]["pages"] += session["pages"] or 0
        reading_session_totals[rid]["seconds"] += session["duration_seconds"] or 0
        book_session_totals["pages"] += session["pages"] or 0
        book_session_totals["seconds"] += session["duration_seconds"] or 0

    for period in all_periods_data:
        fallback_totals = reading_session_totals.get(period.get("reading_id")) or book_session_totals
        period["duration_seconds"] = _estimate_period_seconds(
            period_pages=period.get("pages") or 0,
            explicit_period_seconds=period.get("duration_seconds") or 0,
            is_pct_format=is_pct_format,
            fallback_pages=fallback_totals["pages"],
            fallback_seconds=fallback_totals["seconds"],
        )
        period["duration_display"] = _format_duration(period["duration_seconds"])

    # ── Build per-reading summary ──
    def _fmt_date(iso: str) -> str:
        try:
            dt = datetime.strptime(iso, "%Y-%m-%d")
            return f"{dt.strftime('%b')} {dt.day}, {dt.year}"
        except ValueError:
            return iso

    readings_data = []
    for rr in readings_rows:
        rid = rr["id"]
        r_sessions = [s for s in all_sessions_data if s["reading_id"] == rid]
        r_periods  = [p for p in all_periods_data  if p["reading_id"] == rid]

        if is_pct_format:
            r_pcts = [s["progress_pct"] for s in r_sessions if s.get("progress_pct") is not None]
            r_pcts += [p["progress_pct"] for p in r_periods if p.get("progress_pct") is not None]
            r_total_pages = max(r_pcts) if r_pcts else 0  # stores % for display
            r_sess_secs = sum(s["duration_seconds"] for s in r_sessions)
            r_total_secs = r_sess_secs + sum(p["duration_seconds"] for p in r_periods)
        else:
            r_sess_pages = sum(s["pages"] for s in r_sessions)
            r_sess_secs  = sum(s["duration_seconds"] for s in r_sessions)
            r_per_pages  = sum(p["pages"] for p in r_periods)
            r_per_secs   = sum(p["duration_seconds"] for p in r_periods)
            r_total_pages = r_sess_pages + r_per_pages
            r_total_secs  = r_sess_secs + r_per_secs

        r_avg_pages_per_hour = 0.0
        if r_total_secs > 0 and not is_pct_format:
            r_avg_pages_per_hour = r_total_pages / (r_total_secs / 3600)

        sess_dates   = [s["date"] for s in r_sessions if s["date"]]
        per_starts   = [p["start_date"] for p in r_periods if p.get("start_date")]
        per_ends     = [(p.get("end_date") or p.get("start_date")) for p in r_periods if p.get("start_date")]
        first_raw    = min(sess_dates + per_starts) if (sess_dates + per_starts) else None
        last_raw     = max(sess_dates + per_ends)   if (sess_dates + per_ends)   else None

        readings_data.append({
            "id": rid,
            "reading_number": rr["reading_number"],
            "status": rr["status"],
            "notes": rr["notes"],
            "total_pages": r_total_pages,
            "total_time": _format_duration(r_total_secs),
            "avg_pages_per_hour": r_avg_pages_per_hour,
            "session_count": len(r_sessions),
            "date_started": _fmt_date(first_raw) if first_raw else None,
            "date_finished": _fmt_date(last_raw) if last_raw and rr["status"] == "finished" else None,
        })

    # ── Current reading stats ──
    cur_sessions = [s for s in all_sessions_data if s["reading_id"] == current_reading_id]
    cur_periods  = [p for p in all_periods_data  if p["reading_id"] == current_reading_id]

    tracked_seconds = sum(s["duration_seconds"] for s in cur_sessions)
    period_seconds = sum(p["duration_seconds"] for p in cur_periods)

    if is_pct_format:
        cur_pcts = [s["progress_pct"] for s in cur_sessions if s.get("progress_pct") is not None]
        cur_pcts += [p["progress_pct"] for p in cur_periods if p.get("progress_pct") is not None]
        max_pct = max(cur_pcts) if cur_pcts else 0.0
        total_pages = max_pct  # stores % value
        tracked_pages = 0
        period_pages = 0
        total_seconds = tracked_seconds + period_seconds
    else:
        tracked_pages = sum(s["pages"] for s in cur_sessions)
        period_pages = sum(p["pages"] for p in cur_periods)
        total_pages = tracked_pages + period_pages
        total_seconds = tracked_seconds + period_seconds

    # Default date for "Add Session" form: last session date from current reading
    last_session_row = db.execute(
        "SELECT date FROM sessions WHERE reading_id = ? AND date != '' ORDER BY date DESC LIMIT 1",
        (current_reading_id,),
    ).fetchone()
    last_date = last_session_row["date"] if last_session_row else ""

    daily_activity: dict[str, dict[str, int]] = {}

    def _add_daily_activity(day_str: str, pages: int = 0, seconds: int = 0) -> None:
        if not day_str:
            return
        entry = daily_activity.setdefault(day_str, {"pages": 0, "seconds": 0})
        entry["pages"] += int(pages or 0)
        entry["seconds"] += int(seconds or 0)

    for session in cur_sessions:
        if session["date"]:
            _add_daily_activity(
                session["date"],
                pages=0 if is_pct_format else session["pages"],
                seconds=session["duration_seconds"],
            )
    for period in cur_periods:
        start_day, end_day = _resolve_date_span(period.get("start_date"), period.get("end_date"))
        if start_day and end_day:
            full_days = (end_day - start_day).days + 1
            if full_days > 0:
                s_total = int(period.get("duration_seconds") or 0)
                s_base, s_rem = divmod(s_total, full_days)
                p_total = int(period.get("pages") or 0) if not is_pct_format else 0
                p_base, p_rem = divmod(p_total, full_days)

                for day_str, day_offset in _iter_date_span_with_offset(
                    period.get("start_date"), period.get("end_date")
                ):
                    s_val = s_base + (1 if day_offset < s_rem else 0)
                    p_val = p_base + (1 if day_offset < p_rem else 0) if not is_pct_format else 0
                    _add_daily_activity(day_str, pages=p_val, seconds=s_val)

    unique_dates = set(daily_activity)
    reading_days = len(unique_dates)
    avg_pages_per_day = (total_pages / reading_days) if (reading_days > 0 and not is_pct_format) else 0

    # Max pages and minutes on any single day (current reading)
    pages_by_date = {day: values["pages"] for day, values in daily_activity.items()}
    seconds_by_date = {day: values["seconds"] for day, values in daily_activity.items()}
    max_pages_per_day = (max(pages_by_date.values()) if pages_by_date else 0) if not is_pct_format else 0
    _max_seconds_per_day = max(seconds_by_date.values()) if seconds_by_date else 0
    max_time_per_day = _format_duration(_max_seconds_per_day) if _max_seconds_per_day > 0 else ""

    avg_pages_per_hour = 0.0
    if total_seconds > 0 and not is_pct_format:
        avg_pages_per_hour = total_pages / (total_seconds / 3600)
    paced_session_values = [
        session["pace_pages_per_hour"]
        for session in cur_sessions
        if session["pace_pages_per_hour"] > 0
    ]
    min_session_pace = min(paced_session_values) if paced_session_values else 0.0
    max_session_pace = max(paced_session_values) if paced_session_values else 0.0
    for session in cur_sessions:
        session_pace = session["pace_pages_per_hour"]
        if session_pace > 0 and avg_pages_per_hour > 0:
            session["pace_difference_pct"] = (session_pace - avg_pages_per_hour) / avg_pages_per_hour * 100
            session["pace_bar_percent"] = min(session_pace / (avg_pages_per_hour * 2) * 100, 100)
            session["pace_color"] = _pace_color_from_pace(
                session_pace,
                min_session_pace,
                avg_pages_per_hour,
                max_session_pace,
            )
        else:
            session["pace_difference_pct"] = None
            session["pace_bar_percent"] = 0
            session["pace_color"] = _lerp_linear_rgb(
                SESSION_PACE_AVERAGE_RGB,
                SESSION_PACE_AVERAGE_RGB,
                0.0,
            )

    status = info.get("status", "")
    progress_pct = 0.0
    pages_remaining = 0
    est_time_to_finish = ""

    if is_pct_format:
        progress_pct = min(total_pages, 100.0)  # total_pages holds % for audiobook/ebook
        # Est. time to finish based on content time for audiobooks
        audiobook_total = info.get("total_time_seconds") or 0
        if audiobook_total > 0 and progress_pct > 0 and progress_pct < 100 and status == "reading":
            remaining_content = audiobook_total * (1 - progress_pct / 100)
            est_time_to_finish = _format_duration(int(remaining_content))
    else:
        if effective_pages > 0:
            progress_pct = min(total_pages / effective_pages * 100, 100.0)
            pages_remaining = max(effective_pages - total_pages, 0)
        if pages_remaining > 0 and avg_pages_per_hour > 0 and status == "reading":
            est_seconds = int(pages_remaining / avg_pages_per_hour * 3600)
            est_time_to_finish = _format_duration(est_seconds)

    today = date.today()
    today_iso = today.isoformat()
    today_activity = daily_activity.get(today_iso, {})
    today_pages_read = today_activity.get("pages", 0)
    today_seconds_read = today_activity.get("seconds", 0)
    today_time_read = _format_duration(today_seconds_read) if today_seconds_read > 0 else ""
    planning_avg_pages_per_hour = 0.0
    if book_session_totals["seconds"] > 0 and not is_pct_format:
        planning_avg_pages_per_hour = book_session_totals["pages"] / (book_session_totals["seconds"] / 3600)

    expected_finish_date = info.get("expected_finish_date", "") or ""
    finish_plan_mode = _normalize_finish_plan_mode(info.get("finish_plan_mode"))
    finish_plan = None
    if not is_pct_format and expected_finish_date:
        try:
            target_date = date.fromisoformat(expected_finish_date)
        except ValueError:
            target_date = None

        if target_date and target_date >= today:
            total_plan_days = (target_date - today).days + 1

            def _plan_time(pages: float) -> str:
                if pages <= 0 or planning_avg_pages_per_hour <= 0:
                    return ""
                seconds = math.ceil(pages / planning_avg_pages_per_hour * 3600)
                return _format_duration(seconds)

            if pages_remaining <= 0:
                finish_plan = {
                    "complete": True,
                    "mode": finish_plan_mode,
                    "total_days": total_plan_days,
                    "remaining_days": total_plan_days - 1,
                    "total_periods": total_plan_days,
                    "remaining_periods": total_plan_days - 1,
                    "pages_remaining": 0,
                    "today_pages_read": today_pages_read,
                    "today_time_read": today_time_read,
                    "period_pages_read": today_pages_read,
                    "period_time_read": today_time_read,
                    "pages_today": 0,
                    "pages_per_remaining_day": 0,
                    "time_today": "",
                    "time_per_remaining_day": "",
                    "pages_current_period": 0,
                    "pages_per_remaining_period": 0,
                    "time_current_period": "",
                    "time_per_remaining_period": "",
                    "avg_pages_per_hour": planning_avg_pages_per_hour,
                }
            elif finish_plan_mode == FINISH_PLAN_MODE_WEEKLY:
                current_week_start = today - timedelta(days=today.weekday())
                target_week_start = target_date - timedelta(days=target_date.weekday())
                total_plan_weeks = ((target_week_start - current_week_start).days // 7) + 1
                current_week_pages_read = 0
                current_week_seconds_read = 0
                for day_str, activity in daily_activity.items():
                    try:
                        activity_date = date.fromisoformat(day_str)
                    except (TypeError, ValueError):
                        continue
                    if current_week_start <= activity_date <= today:
                        current_week_pages_read += activity.get("pages", 0)
                        current_week_seconds_read += activity.get("seconds", 0)

                current_week_time_read = (
                    _format_duration(current_week_seconds_read)
                    if current_week_seconds_read > 0 else ""
                )
                pages_at_start_of_week = pages_remaining + current_week_pages_read
                planned_pages_this_week = pages_at_start_of_week / total_plan_weeks
                pages_this_week = max(planned_pages_this_week - current_week_pages_read, 0)
                week_goal_reached = current_week_pages_read >= planned_pages_this_week
                remaining_weeks = total_plan_weeks - 1
                pages_after_this_week = max(pages_remaining - pages_this_week, 0)
                pages_per_remaining_week = (
                    pages_after_this_week / remaining_weeks if remaining_weeks > 0 else 0
                )

                finish_plan = {
                    "complete": False,
                    "mode": finish_plan_mode,
                    "total_days": total_plan_days,
                    "remaining_days": total_plan_days - 1,
                    "total_periods": total_plan_weeks,
                    "remaining_periods": remaining_weeks,
                    "pages_remaining": pages_remaining,
                    "today_pages_read": today_pages_read,
                    "today_time_read": today_time_read,
                    "period_pages_read": current_week_pages_read,
                    "period_time_read": current_week_time_read,
                    "period_goal_reached": week_goal_reached,
                    "pages_today": 0,
                    "pages_per_remaining_day": 0,
                    "time_today": "",
                    "time_per_remaining_day": "",
                    "pages_current_period": pages_this_week,
                    "pages_per_remaining_period": pages_per_remaining_week,
                    "time_current_period": _plan_time(pages_this_week),
                    "time_per_remaining_period": _plan_time(pages_per_remaining_week),
                    "avg_pages_per_hour": planning_avg_pages_per_hour,
                }
            else:
                pages_at_start_of_today = pages_remaining + today_pages_read
                planned_pages_today = pages_at_start_of_today / total_plan_days
                pages_today = max(planned_pages_today - today_pages_read, 0)
                today_goal_reached = today_pages_read >= planned_pages_today
                remaining_days = total_plan_days - 1
                pages_after_today = max(pages_remaining - pages_today, 0)
                pages_per_remaining_day = (
                    pages_after_today / remaining_days if remaining_days > 0 else 0
                )

                finish_plan = {
                    "complete": False,
                    "mode": finish_plan_mode,
                    "total_days": total_plan_days,
                    "remaining_days": remaining_days,
                    "total_periods": total_plan_days,
                    "remaining_periods": remaining_days,
                    "pages_remaining": pages_remaining,
                    "today_pages_read": today_pages_read,
                    "today_time_read": today_time_read,
                    "period_pages_read": today_pages_read,
                    "period_time_read": today_time_read,
                    "period_goal_reached": today_goal_reached,
                    "today_goal_reached": today_goal_reached,
                    "pages_today": pages_today,
                    "pages_per_remaining_day": pages_per_remaining_day,
                    "time_today": _plan_time(pages_today),
                    "time_per_remaining_day": _plan_time(pages_per_remaining_day),
                    "pages_current_period": pages_today,
                    "pages_per_remaining_period": pages_per_remaining_day,
                    "time_current_period": _plan_time(pages_today),
                    "time_per_remaining_period": _plan_time(pages_per_remaining_day),
                    "avg_pages_per_hour": planning_avg_pages_per_hour,
                }

    source_obj = None
    if info.get("source_id"):
        source_obj = _get_source_by_id(info["source_id"])

    # Date Started and Date Finished (current reading)
    cur_sess_dates   = [s["date"]       for s in cur_sessions if s["date"]]
    cur_per_starts   = [p["start_date"] for p in cur_periods  if p.get("start_date")]
    cur_per_ends     = [(p.get("end_date") or p.get("start_date")) for p in cur_periods if p.get("start_date")]
    _ds_raw = min(cur_sess_dates + cur_per_starts) if (cur_sess_dates + cur_per_starts) else None
    _df_raw = max(cur_sess_dates + cur_per_ends)   if (cur_sess_dates + cur_per_ends)   else None
    date_started  = _fmt_date(_ds_raw)  if _ds_raw  else None
    date_finished = _fmt_date(_df_raw)  if _df_raw  else None

    ratings = _load_ratings(book_id)
    avg_rating = _calc_avg_rating(ratings)

    # ── Build Gantt timeline for this book (per-reading bars) ──
    from datetime import timedelta as _td
    book_color = info.get("cover_color", "") or "#888888"

    # Collect active dates per reading
    reading_active_dates: dict[str, set[date]] = {}  # reading_id → set of dates
    for s in all_sessions_data:
        if s["date"] and s["reading_id"]:
            rid = s["reading_id"]
            reading_active_dates.setdefault(rid, set())
            try:
                reading_active_dates[rid].add(date.fromisoformat(s["date"]))
            except (ValueError, TypeError):
                pass
    for p in all_periods_data:
        sd_str = p.get("start_date", "")
        ed_str = p.get("end_date", "")
        rid = p.get("reading_id")
        if sd_str and rid:
            reading_active_dates.setdefault(rid, set())
            for day_str in _iter_date_span(sd_str, ed_str):
                try:
                    reading_active_dates[rid].add(date.fromisoformat(day_str))
                except (ValueError, TypeError):
                    pass

    # Only include the currently selected reading in the Gantt
    current_gantt_dates = reading_active_dates.get(current_reading_id, set())

    book_gantt_data = None
    if current_gantt_dates:
        global_start = min(current_gantt_dates)
        global_end = max(current_gantt_dates)
        total_span_days = (global_end - global_start).days + 1

        def _build_segments(sorted_active, ref_start):
            segs = []
            if not sorted_active:
                return segs
            seg_s = sorted_active[0]
            seg_e = sorted_active[0]
            for d in sorted_active[1:]:
                if (d - seg_e).days <= 1:
                    seg_e = d
                else:
                    segs.append({"start": (seg_s - ref_start).days, "end": (seg_e - ref_start).days})
                    seg_s = d
                    seg_e = d
            segs.append({"start": (seg_s - ref_start).days, "end": (seg_e - ref_start).days})
            return segs

        # Build bar for the current reading only
        gantt_readings = []
        for rr in readings_rows:
            rid = rr["id"]
            if rid != current_reading_id:
                continue
            dates = reading_active_dates.get(rid, set())
            if not dates:
                continue
            sorted_d = sorted(dates)
            gantt_readings.append({
                "reading_number": rr["reading_number"],
                "reading_id": rid,
                "segments": _build_segments(sorted_d, global_start),
                "start_day": (sorted_d[0] - global_start).days,
                "end_day": (sorted_d[-1] - global_start).days,
                "start_label": sorted_d[0].isoformat(),
                "end_label": sorted_d[-1].isoformat(),
            })

        # Build month labels relative to global span
        gantt_months = []
        total_months_approx = total_span_days / 30.4
        if total_months_approx > 48:
            month_step = 12
        elif total_months_approx > 24:
            month_step = 6
        elif total_months_approx > 12:
            month_step = 3
        else:
            month_step = 1
        m_date = global_start.replace(day=1)
        month_idx = 0
        while m_date <= global_end:
            label_date = max(m_date, global_start)
            offset_day = (label_date - global_start).days
            if offset_day <= total_span_days * 0.95:
                if month_idx % month_step == 0:
                    gantt_months.append({
                        "label": label_date.strftime("%b %Y") if total_span_days > 60 else label_date.strftime("%b %d"),
                        "offset": offset_day,
                    })
            month_idx += 1
            if m_date.month == 12:
                m_date = m_date.replace(year=m_date.year + 1, month=1)
            else:
                m_date = m_date.replace(month=m_date.month + 1)

        book_gantt_data = {
            "color": book_color,
            "readings": gantt_readings,
            "total_days": total_span_days,
            "months": gantt_months,
            "start_label": global_start.isoformat(),
            "end_label": global_end.isoformat(),
        }

    # Build reading_id → reading_number map for template
    reading_num_map = {rr["id"]: rr["reading_number"] for rr in readings_rows}

    similar_works = _build_similar_works(db, book_id, info, _get_similar_works_fields())
    chapters, chapter_numbering = _load_chapters(db, book_id)

    # Series info (many-to-many)
    series_list_book = []
    sr_rows = db.execute("""
        SELECT s.id, s.name, bs.series_index
        FROM book_series bs
        JOIN series s ON s.id = bs.series_id
        WHERE bs.book_id = ?
        ORDER BY s.name COLLATE NOCASE
    """, (book_id,)).fetchall()
    for sr in sr_rows:
        series_list_book.append({"id": sr["id"], "name": sr["name"], "series_index": sr["series_index"] or ""})

    # ── Edition data ────────────────────────────────────────────────────
    work_id = info.get("work_id")
    editions = []
    work_total_readings = 0
    if work_id:
        editions = _get_editions(db, work_id)
        # Count total finished readings across all editions of this work
        ed_ids = [e["id"] for e in editions]
        if ed_ids:
            ph = ",".join("?" * len(ed_ids))
            work_total_readings = db.execute(
                f"SELECT COUNT(*) AS c FROM readings WHERE book_id IN ({ph}) AND status = 'finished'",
                ed_ids,
            ).fetchone()["c"]

    # Books that can be linked as editions (same library, not already in this work group)
    exclude_ids = [e["id"] for e in editions] if editions else [book_id]
    ph = ",".join("?" * len(exclude_ids))
    all_linkable_books = db.execute(
        f"SELECT id, name, language FROM books WHERE library_id = ? AND id NOT IN ({ph}) ORDER BY name COLLATE NOCASE",
        [info["library_id"]] + exclude_ids,
    ).fetchall()
    latest_annotation_row = db.execute(
        "SELECT id, text, page, date FROM annotations WHERE book_id = ? ORDER BY id DESC LIMIT 1",
        (book_id,),
    ).fetchone()
    latest_annotation = dict(latest_annotation_row) if latest_annotation_row else None
    characters = [_character_from_row(row) for row in db.execute(
        "SELECT id, display_order, name, description, biography, importance, roles, deceased, has_portrait, portrait_hash FROM characters "
        "WHERE book_id = ? ORDER BY display_order, name COLLATE NOCASE, id",
        (book_id,),
    ).fetchall()]
    _attach_character_portraits(db, characters)

    return render_template(
        "book_detail.html",
        book_id=book_id,
        info=info,
        sessions=cur_sessions,
        all_sessions=all_sessions_data,
        total_pages=total_pages,
        total_time=_format_duration(total_seconds),
        reading_infographic={
            "id": book_id,
            "name": info.get("name", "") or "",
            "subtitle": info.get("subtitle", "") or "",
            "author": info.get("author", "") or "",
            "has_cover": bool(info.get("has_cover")),
            "cover_hash": info.get("cover_hash", "") or "",
            "reading_number": current_reading["reading_number"],
            "status": current_reading["status"] or "",
            "date_started": _ds_raw,
            "date_finished": _df_raw if current_reading["status"] == "finished" else None,
            "rating": avg_rating or 0,
            "total_pages": total_pages,
            "progress_pct": progress_pct,
            "total_seconds": total_seconds,
            "reading_days": reading_days,
            "avg_pages_per_day": avg_pages_per_day,
            "max_pages_per_day": max_pages_per_day,
            "max_seconds_per_day": _max_seconds_per_day,
            "reading_timeline": book_gantt_data,
            "avg_pages_per_hour": avg_pages_per_hour,
            "session_count": len(cur_sessions),
            "period_count": len(cur_periods),
            "is_pct_format": is_pct_format,
            "version": APP_VERSION,
        },
        effective_pages=effective_pages,
        has_cover=bool(info.get("has_cover")),
        last_date=last_date,
        today_iso=today_iso,
        expected_finish_date=expected_finish_date,
        finish_plan_mode=finish_plan_mode,
        finish_plan=finish_plan,
        current_reading_status=current_reading["status"] or "",
        reading_days=reading_days,
        avg_pages_per_day=avg_pages_per_day,
        avg_pages_per_hour=avg_pages_per_hour,
        max_pages_per_day=max_pages_per_day,
        max_time_per_day=max_time_per_day,
        progress_pct=progress_pct,
        pages_remaining=pages_remaining,
        est_time_to_finish=est_time_to_finish,
        is_pct_format=is_pct_format,
        reading_periods=cur_periods,
        all_periods=all_periods_data,
        now_year=datetime.now().year,
        source_obj=source_obj,
        ratings=ratings,
        avg_rating=avg_rating,
        rating_dimensions=RATING_DIMENSIONS,
        date_started=date_started,
        date_finished=date_finished,
        readings=readings_data,
        current_reading_id=current_reading_id,
        current_reading_number=current_reading["reading_number"],
        reading_num_map=reading_num_map,
        has_multiple_readings=len(readings_data) > 1,
        session_pace_min_rgb=SESSION_PACE_MIN_RGB,
        session_pace_average_rgb=SESSION_PACE_AVERAGE_RGB,
        session_pace_max_rgb=SESSION_PACE_MAX_RGB,
        book_gantt=book_gantt_data,
        series_list_book=series_list_book,
        chapters=chapters,
        chapter_count=sum(not chapter["is_skippable"] for chapter in chapters),
        chapter_numbering=chapter_numbering,
        editions=editions,
        work_total_readings=work_total_readings,
        all_linkable_books=all_linkable_books,
        taxonomy_fields=TAXONOMY_FIELDS,
        taxonomy_counts=taxonomy_counts,
        suggestions=_collect_field_values(*TAXONOMY_FIELD_NAMES),
        latest_annotation=latest_annotation,
        characters=characters,
        character_importance_options=CHARACTER_IMPORTANCE_OPTIONS,
        character_role_options=CHARACTER_ROLE_OPTIONS,
        dictionary_sources=DICTIONARY_SOURCES,
        dictionary_languages=DICTIONARY_LANGUAGES,
        dictionary_default_language=_dictionary_language_code(info.get("language", "")),
        similar_works=similar_works,
        quotes=[dict(r) for r in db.execute(
            "SELECT * FROM quotes WHERE book_id = ? ORDER BY CASE WHEN page IS NULL THEN 1 ELSE 0 END, page", (book_id,)
        ).fetchall()],
        annotations=[dict(r) for r in db.execute(
            "SELECT * FROM annotations WHERE book_id = ? ORDER BY CASE WHEN page IS NULL THEN 1 ELSE 0 END, page", (book_id,)
        ).fetchall()],
        words=[dict(r) for r in db.execute(
            "SELECT * FROM words WHERE book_id = ? ORDER BY word COLLATE NOCASE", (book_id,)
        ).fetchall()],
        word_translation_languages=_collect_word_translation_languages(
            info.get("language", ""),
            info.get("original_language", ""),
        ),
    )


@app.route("/cover/<book_id>")
def book_cover(book_id: str):
    db = get_db()

    row = db.execute("SELECT cover_hash FROM books WHERE id = ? AND has_cover = 1", (book_id,)).fetchone()
    if not row:
        abort(404)
    cover_hash = row["cover_hash"] or ""

    etag_from_client = request.headers.get("If-None-Match", "").strip(' "')
    if etag_from_client and etag_from_client == cover_hash:
        resp = make_response("", 304)
        resp.headers["ETag"] = f'"{cover_hash}"'
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp

    # Serve from filesystem
    img_path = _cover_path(book_id)
    if img_path.exists():
        resp = make_response(img_path.read_bytes())
        resp.headers["Content-Type"] = "image/webp"
        resp.headers["ETag"] = f'"{cover_hash}"'
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp

    # Fallback: legacy BLOB still in DB (not yet migrated)
    blob_row = db.execute("SELECT cover FROM books WHERE id = ?", (book_id,)).fetchone()
    if blob_row and blob_row["cover"]:
        resp = make_response(blob_row["cover"])
        resp.headers["Content-Type"] = "image/jpeg"
        resp.headers["ETag"] = f'"{cover_hash}"'
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp

    abort(404)


@app.route("/cover_thumb/<book_id>")
def book_cover_thumb(book_id: str):
    """Serve a thumbnail version of a book cover (300 px wide)."""
    db = get_db()

    row = db.execute(
        "SELECT cover_thumb, cover_hash FROM books WHERE id = ? AND has_cover = 1",
        (book_id,),
    ).fetchone()
    if not row:
        abort(404)
    cover_hash = row["cover_hash"] or ""

    etag_from_client = request.headers.get("If-None-Match", "").strip(' "')
    if etag_from_client and ("t-" + cover_hash) == etag_from_client:
        resp = make_response("", 304)
        resp.headers["ETag"] = f'"t-{cover_hash}"'
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp

    if not row["cover_thumb"]:
        abort(404)

    resp = make_response(row["cover_thumb"])
    resp.headers["Content-Type"] = "image/jpeg"
    resp.headers["ETag"] = f'"t-{cover_hash}"'
    resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return resp


@app.route("/character_portrait/<int:character_id>")
def character_portrait(character_id: int):
    """Serve a character's primary full-size portrait."""
    row = _primary_character_portrait(get_db(), character_id)
    if not row:
        abort(404)

    return _character_portrait_image_response(row)


@app.route("/character_portrait_image/<int:portrait_id>")
def character_portrait_image(portrait_id: int):
    """Serve one full-size portrait from a character's gallery."""
    row = get_db().execute(
        "SELECT id, portrait_hash, portrait_thumb FROM character_portraits WHERE id = ?",
        (portrait_id,),
    ).fetchone()
    if not row:
        abort(404)
    return _character_portrait_image_response(row)


def _character_portrait_image_response(row: sqlite3.Row) -> Response:
    portrait_hash = row["portrait_hash"] or ""
    etag_from_client = request.headers.get("If-None-Match", "").strip(' "')
    if etag_from_client and portrait_hash == etag_from_client:
        resp = make_response("", 304)
        resp.headers["ETag"] = f'"{portrait_hash}"'
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp

    portrait_path = _character_portrait_path(row["id"])
    if portrait_path.exists():
        resp = make_response(portrait_path.read_bytes())
        resp.headers["Content-Type"] = "image/webp"
        resp.headers["ETag"] = f'"{portrait_hash}"'
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp

    if row["portrait_thumb"]:
        resp = make_response(row["portrait_thumb"])
        resp.headers["Content-Type"] = "image/jpeg"
        resp.headers["ETag"] = f'"{portrait_hash}"'
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp

    abort(404)


@app.route("/character_portrait/<int:character_id>/download")
def download_character_portrait(character_id: int):
    """Download a character's primary original portrait."""
    row = get_db().execute(
        "SELECT c.name, p.id, p.portrait_thumb FROM character_portraits p "
        "JOIN characters c ON c.id = p.character_id "
        "WHERE p.character_id = ? ORDER BY p.is_primary DESC, p.display_order, p.id LIMIT 1",
        (character_id,),
    ).fetchone()
    if not row:
        abort(404)

    return _character_portrait_download_response(row["name"], row["id"], row["portrait_thumb"])


@app.route("/character_portrait_image/<int:portrait_id>/download")
def download_character_portrait_image(portrait_id: int):
    """Download one original portrait from a character's gallery."""
    row = get_db().execute(
        "SELECT c.name, p.id, p.portrait_thumb FROM character_portraits p "
        "JOIN characters c ON c.id = p.character_id WHERE p.id = ?",
        (portrait_id,),
    ).fetchone()
    if not row:
        abort(404)

    return _character_portrait_download_response(row["name"], row["id"], row["portrait_thumb"])


def _character_portrait_download_response(
    character_name: str,
    portrait_id: int,
    portrait_thumb: bytes | None,
) -> Response:
    portrait_path = _character_portrait_path(portrait_id)
    portrait_blob = portrait_path.read_bytes() if portrait_path.exists() else portrait_thumb
    if not portrait_blob:
        abort(404)

    image_format = ""
    try:
        with Image.open(io.BytesIO(portrait_blob)) as image:
            image_format = (image.format or "").upper()
    except Exception:
        pass

    format_details = {
        "JPEG": ("image/jpeg", "jpg"),
        "PNG": ("image/png", "png"),
        "WEBP": ("image/webp", "webp"),
        "GIF": ("image/gif", "gif"),
        "BMP": ("image/bmp", "bmp"),
        "TIFF": ("image/tiff", "tiff"),
        "AVIF": ("image/avif", "avif"),
        "HEIF": ("image/heif", "heif"),
    }
    content_type, extension = format_details.get(image_format, ("image/webp", "webp"))
    filename_base = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", character_name or "character")
    filename_base = re.sub(r"\s+", " ", filename_base).strip(" .")[:120] or "character"
    fallback_base = re.sub(r"[^A-Za-z0-9._ -]+", "-", filename_base).strip(" .")[:120] or "character"
    filename = f"{filename_base}.{extension}"
    fallback_filename = f"{fallback_base}.{extension}"

    response = make_response(portrait_blob)
    response.headers["Content-Type"] = content_type
    response.headers["Content-Disposition"] = (
        f'attachment; filename="{fallback_filename}"; '
        f"filename*=UTF-8''{urllib.parse.quote(filename, safe='')}"
    )
    return response


@app.route("/character_portrait_thumb/<int:character_id>")
def character_portrait_thumb(character_id: int):
    """Serve a thumbnail of a character's primary portrait."""
    return _character_portrait_thumbnail_response(
        _primary_character_portrait(get_db(), character_id)
    )


@app.route("/character_portrait_image/<int:portrait_id>/thumbnail")
def character_portrait_image_thumbnail(portrait_id: int):
    """Serve a thumbnail for one portrait in a character's gallery."""
    row = get_db().execute(
        "SELECT portrait_thumb, portrait_hash FROM character_portraits WHERE id = ?",
        (portrait_id,),
    ).fetchone()
    return _character_portrait_thumbnail_response(row)


def _character_portrait_thumbnail_response(row: sqlite3.Row | None) -> Response:
    if not row or not row["portrait_thumb"]:
        abort(404)
    portrait_hash = row["portrait_hash"] or ""
    etag_from_client = request.headers.get("If-None-Match", "").strip(' "')
    if etag_from_client and ("t-" + portrait_hash) == etag_from_client:
        resp = make_response("", 304)
        resp.headers["ETag"] = f'"t-{portrait_hash}"'
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp

    resp = make_response(row["portrait_thumb"])
    resp.headers["Content-Type"] = "image/jpeg"
    resp.headers["ETag"] = f'"t-{portrait_hash}"'
    resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return resp


@app.route("/book/<book_id>/ratings", methods=["POST"])
def save_ratings(book_id: str):
    db = get_db()
    book = db.execute("SELECT id FROM books WHERE id = ?", (book_id,)).fetchone()
    if not book:
        abort(404)
    ratings = {}
    for group in RATING_DIMENSIONS:
        for item in group["items"]:
            val = request.form.get(item["key"], "").strip()
            if val:
                try:
                    ratings[item["key"]] = int(val)
                except ValueError:
                    pass
    _save_ratings(book_id, ratings)
    flash("Ratings saved.", "success")
    return redirect(url_for("book_detail", book_id=book_id))


# ═══════════════════════════════════════════════════════════════════════════
# Routes – Chapter CRUD
# ═══════════════════════════════════════════════════════════════════════════

@app.route("/book/<book_id>/chapters/add", methods=["POST"])
def add_chapter(book_id: str):
    db = get_db()
    if not db.execute("SELECT id FROM books WHERE id = ?", (book_id,)).fetchone():
        abort(404)

    values, validation_error = _chapter_form_values()
    if validation_error:
        flash(validation_error, "error")
        return _chapter_redirect(book_id)

    name, start_page, end_page, is_skippable = values
    db.execute(
        "INSERT INTO chapters (book_id, name, start_page, end_page, is_skippable) "
        "VALUES (?, ?, ?, ?, ?)",
        (book_id, name, start_page, end_page, is_skippable),
    )
    db.commit()
    flash("Chapter added.", "success")
    return _chapter_redirect(book_id)


@app.route("/book/<book_id>/chapters/<int:chapter_id>/edit", methods=["POST"])
def edit_chapter(book_id: str, chapter_id: int):
    db = get_db()
    if not db.execute("SELECT id FROM books WHERE id = ?", (book_id,)).fetchone():
        abort(404)
    if not db.execute(
        "SELECT id FROM chapters WHERE id = ? AND book_id = ?",
        (chapter_id, book_id),
    ).fetchone():
        abort(404)

    values, validation_error = _chapter_form_values()
    if validation_error:
        flash(validation_error, "error")
        return _chapter_redirect(book_id)

    name, start_page, end_page, is_skippable = values
    db.execute(
        "UPDATE chapters SET name = ?, start_page = ?, end_page = ?, is_skippable = ? "
        "WHERE id = ? AND book_id = ?",
        (name, start_page, end_page, is_skippable, chapter_id, book_id),
    )
    db.commit()
    flash("Chapter updated.", "success")
    return _chapter_redirect(book_id)


@app.route("/book/<book_id>/chapters/<int:chapter_id>/delete", methods=["POST"])
def delete_chapter(book_id: str, chapter_id: int):
    db = get_db()
    if not db.execute("SELECT id FROM books WHERE id = ?", (book_id,)).fetchone():
        abort(404)
    result = db.execute(
        "DELETE FROM chapters WHERE id = ? AND book_id = ?",
        (chapter_id, book_id),
    )
    if result.rowcount == 0:
        abort(404)
    db.commit()
    flash("Chapter deleted.", "success")
    return _chapter_redirect(book_id)


# ═══════════════════════════════════════════════════════════════════════════
# Routes – Public dictionary helpers
# ═══════════════════════════════════════════════════════════════════════════

def _dictionary_language_code(value: str) -> str:
    normalized = (value or "").strip().casefold()
    if normalized in DICTIONARY_LANGUAGE_CODES:
        return normalized
    return DICTIONARY_LANGUAGE_ALIASES.get(normalized, "en")


def _fetch_public_json(url: str) -> dict | list:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": f"Librarium/{APP_VERSION}"},
    )
    with urllib.request.urlopen(req, timeout=10) as response:
        payload = response.read(2_000_000)
    return json.loads(payload.decode("utf-8"))


def _unique_dictionary_values(values: list[str]) -> list[str]:
    result = []
    seen = set()
    for value in values:
        normalized = _dictionary_plain_text(value)
        key = normalized.casefold()
        if normalized and key not in seen:
            seen.add(key)
            result.append(normalized)
    return result


def _parse_free_dictionary_result(data: list) -> tuple[list[str], list[str]]:
    definitions = []
    synonyms = []
    for entry in data if isinstance(data, list) else []:
        for meaning in entry.get("meanings", []):
            part_of_speech = _dictionary_plain_text(meaning.get("partOfSpeech", ""))
            for definition_data in meaning.get("definitions", []):
                text = _dictionary_plain_text(definition_data.get("definition", ""))
                if text:
                    definitions.append(
                        f"{part_of_speech}: {text}" if part_of_speech else text
                    )
                synonyms.extend(meaning.get("synonyms", []))
                synonyms.extend(definition_data.get("synonyms", []))
                if len(definitions) >= 12:
                    break
            if len(definitions) >= 12:
                break
        if len(definitions) >= 12:
            break
    return definitions, _unique_dictionary_values(synonyms)


def _parse_wiktionary_result(data: dict, language: str) -> tuple[list[str], list[str]]:
    entries = data.get(language, []) if isinstance(data, dict) else []
    if not entries and language != "en" and isinstance(data, dict):
        entries = data.get("en", [])

    definitions = []
    synonyms = []
    for entry in entries if isinstance(entries, list) else []:
        part_of_speech = _dictionary_plain_text(entry.get("partOfSpeech", ""))
        for definition_data in entry.get("definitions", []):
            text = _dictionary_plain_text(definition_data.get("definition", ""))
            if text:
                definitions.append(
                    f"{part_of_speech}: {text}" if part_of_speech else text
                )
            synonyms.extend(definition_data.get("synonyms", []))
            if len(definitions) >= 12:
                break
        if len(definitions) >= 12:
            break
    return definitions, _unique_dictionary_values(synonyms)


@app.route("/api/dictionary_lookup")
def dictionary_lookup():
    word = request.args.get("word", "").strip()
    source = request.args.get("source", "free_dictionary").strip()
    language = request.args.get("language", "en").strip().casefold()
    source_keys = {item["key"] for item in DICTIONARY_SOURCES}
    if not word:
        return jsonify({"error": "Enter a word to look up."}), 400
    if len(word) > 120:
        return jsonify({"error": "The word is too long."}), 400
    if source not in source_keys:
        return jsonify({"error": "Unknown dictionary source."}), 400
    if language not in DICTIONARY_LANGUAGE_CODES:
        return jsonify({"error": "Unknown dictionary language."}), 400

    encoded_word = urllib.parse.quote(word, safe="")
    if source == "free_dictionary":
        lookup_url = f"https://api.dictionaryapi.dev/api/v2/entries/{language}/{encoded_word}"
    else:
        lookup_url = f"https://{language}.wiktionary.org/api/rest_v1/page/definition/{encoded_word}"

    try:
        data = _fetch_public_json(lookup_url)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return jsonify({"error": "Word not found."}), 404
        return jsonify({"error": "The dictionary service returned an error."}), 502
    except (urllib.error.URLError, json.JSONDecodeError, OSError):
        return jsonify({"error": "Could not reach the dictionary service."}), 502

    if source == "free_dictionary":
        definitions, synonyms = _parse_free_dictionary_result(data)
    else:
        definitions, synonyms = _parse_wiktionary_result(data, language)
    if not definitions:
        return jsonify({"error": "No definition was found."}), 404

    source_label = next(
        item["label"] for item in DICTIONARY_SOURCES if item["key"] == source
    )
    return jsonify({
        "ok": True,
        "word": word,
        "definition": "\n".join(definitions),
        "synonyms": ", ".join(synonyms),
        "source": source_label,
    })


@app.route("/api/dictionary_translate")
def dictionary_translate():
    word = request.args.get("word", "").strip()
    source_language = request.args.get("source_language", "en").strip().casefold()
    target_language = request.args.get("target_language", "").strip().casefold()
    if not word:
        return jsonify({"error": "Enter a word to translate."}), 400
    if source_language not in DICTIONARY_LANGUAGE_CODES:
        return jsonify({"error": "Unknown source language."}), 400
    if target_language not in DICTIONARY_LANGUAGE_CODES:
        return jsonify({"error": "Choose a target language."}), 400
    if source_language == target_language:
        return jsonify({"error": "Choose a language different from the source."}), 400

    query = urllib.parse.urlencode({
        "q": word,
        "langpair": f"{source_language}|{target_language}",
    })
    try:
        data = _fetch_public_json(f"https://api.mymemory.translated.net/get?{query}")
    except (urllib.error.HTTPError, urllib.error.URLError, json.JSONDecodeError, OSError):
        return jsonify({"error": "Could not reach the translation service."}), 502

    response_data = data.get("responseData", {}) if isinstance(data, dict) else {}
    translated = _dictionary_plain_text(response_data.get("translatedText", ""))
    if not translated or str(data.get("responseStatus", "200")) != "200":
        return jsonify({"error": "No translation was found."}), 404
    return jsonify({"ok": True, "translation": translated})


# ═══════════════════════════════════════════════════════════════════════════
# Routes – Annotation CRUD (Quotes, Annotations, Words)
# ═══════════════════════════════════════════════════════════════════════════

# ── Quotes ──

@app.route("/book/<book_id>/quotes/add", methods=["POST"])
def add_quote(book_id: str):
    db = get_db()
    if not db.execute("SELECT id FROM books WHERE id = ?", (book_id,)).fetchone():
        abort(404)
    text = sanitize_html(request.form.get("text", "").strip())
    page_str = request.form.get("page", "").strip()
    page = int(page_str) if page_str.isdigit() else None
    if text:
        cursor = db.execute("INSERT INTO quotes (book_id, text, page) VALUES (?, ?, ?)",
                            (book_id, text, page))
        db.commit()
        if _annotation_wants_json():
            return jsonify({"ok": True, "id": cursor.lastrowid})
    elif _annotation_wants_json():
        return jsonify({"ok": False, "error": "Quote text is required."}), 400
    return redirect(url_for("book_detail", book_id=book_id, _anchor="quotes"))


@app.route("/book/<book_id>/quotes/<int:qid>/edit", methods=["POST"])
def edit_quote(book_id: str, qid: int):
    db = get_db()
    text = sanitize_html(request.form.get("text", "").strip())
    page_str = request.form.get("page", "").strip()
    page = int(page_str) if page_str else None
    if text:
        db.execute("UPDATE quotes SET text = ?, page = ? WHERE id = ? AND book_id = ?",
                   (text, page, qid, book_id))
        db.commit()
    return redirect(url_for("book_detail", book_id=book_id, _anchor="quotes"))


@app.route("/book/<book_id>/quotes/<int:qid>/delete", methods=["POST"])
def delete_quote(book_id: str, qid: int):
    db = get_db()
    db.execute("DELETE FROM quotes WHERE id = ? AND book_id = ?", (qid, book_id))
    db.commit()
    return redirect(url_for("book_detail", book_id=book_id, _anchor="quotes"))


# ── Annotations ──

def _annotation_wants_json() -> bool:
    return "application/json" in request.headers.get("Accept", "").lower()

def _markdown_single_line(value: object, fallback: str = "") -> str:
    text = re.sub(r"[\r\n]+", " ", str(value or "")).strip()
    return text or fallback


def _book_markdown_filename(book_title: str, suffix: str) -> str:
    filename = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", book_title or "book")
    filename = re.sub(r"\s+", " ", filename).strip(" .")[:120]
    return f"{filename or 'book'} - {suffix}.md"


def _markdown_download_response(content: str, filename: str, fallback_filename: str):
    response = make_response(content)
    encoded_filename = urllib.parse.quote(filename, safe="")
    response.headers["Content-Type"] = "text/markdown; charset=utf-8"
    response.headers["Content-Disposition"] = (
        f'attachment; filename="{fallback_filename}"; filename*=UTF-8\'\'{encoded_filename}'
    )
    return response


def _classification_markdown(book_title: str, info: dict) -> str:
    title = _markdown_single_line(book_title, "Untitled")
    lines = [f"# {title}", "", "## Classification", ""]
    has_values = False
    for taxonomy_field in TAXONOMY_FIELDS:
        values = sorted(
            [
                _markdown_single_line(value)
                for value in (info.get(taxonomy_field["field"], "") or "").split(";")
                if value.strip()
            ],
            key=str.casefold,
        )
        if not values:
            continue
        has_values = True
        lines.append(f"### {taxonomy_field['label']}")
        lines.extend(f"- {value}" for value in values)
        lines.append("")
    if not has_values:
        lines.append("No classification yet.")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _characters_markdown(book_title: str, characters: list[dict]) -> str:
    title = _markdown_single_line(book_title, "Untitled")
    lines = [f"# {title}", "", "## Characters", ""]
    if not characters:
        lines.extend(["No characters yet.", ""])
    for index, character in enumerate(characters):
        name = _markdown_single_line(character.get("name"), "Unnamed character")
        lines.extend([f"### {name}", ""])
        importance = _markdown_single_line(character.get("importance"))
        roles = ", ".join(
            _markdown_single_line(role)
            for role in (character.get("roles") or [])
            if _markdown_single_line(role)
        )
        if importance:
            lines.append(f"**Importance:** {importance}")
        if roles:
            lines.append(f"**Roles:** {roles}")
        description = str(character.get("description") or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        if description:
            lines.extend(["", "**Description**", "", description])
        biography = str(character.get("biography") or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        if biography:
            lines.extend(["", "**Biography**", "", biography])
        if index < len(characters) - 1:
            lines.extend(["", ""])
    return "\n".join(lines).rstrip() + "\n"


def _annotations_markdown(book_title: str, annotations) -> str:
    title = re.sub(r"[\r\n]+", " ", (book_title or "Untitled")).strip() or "Untitled"
    lines = [f"# {title}", "", "## Annotations", ""]
    for index, annotation in enumerate(annotations):
        if index:
            lines.extend(["", ""])
        lines.append(annotation["text"] or "")
    return "\n".join(lines) + "\n"


def _annotations_markdown_filename(book_title: str) -> str:
    return _book_markdown_filename(book_title, "annotations")


@app.route("/book/<book_id>/classification/export")
def export_classification_markdown(book_id: str):
    db = get_db()
    book = db.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
    if not book:
        abort(404)
    info = _apply_work_taxonomy(db, book)
    filename = _book_markdown_filename(info.get("name"), "classification")
    return _markdown_download_response(
        _classification_markdown(info.get("name"), info),
        filename,
        "classification.md",
    )


@app.route("/book/<book_id>/characters/export")
def export_characters_markdown(book_id: str):
    db = get_db()
    book = db.execute("SELECT name FROM books WHERE id = ?", (book_id,)).fetchone()
    if not book:
        abort(404)
    characters = [
        _character_from_row(row)
        for row in db.execute(
            "SELECT id, display_order, name, description, biography, importance, roles, deceased "
            "FROM characters WHERE book_id = ? "
            "ORDER BY display_order, name COLLATE NOCASE, id",
            (book_id,),
        ).fetchall()
    ]
    filename = _book_markdown_filename(book["name"], "characters")
    return _markdown_download_response(
        _characters_markdown(book["name"], characters),
        filename,
        "characters.md",
    )


@app.route("/book/<book_id>/annotations/export")
def export_annotations_markdown(book_id: str):
    db = get_db()
    book = db.execute("SELECT name FROM books WHERE id = ?", (book_id,)).fetchone()
    if not book:
        abort(404)
    annotations = db.execute(
        "SELECT text, page FROM annotations WHERE book_id = ? "
        "ORDER BY CASE WHEN page IS NULL THEN 1 ELSE 0 END, page, id",
        (book_id,),
    ).fetchall()
    return _markdown_download_response(
        _annotations_markdown(book["name"], annotations),
        _annotations_markdown_filename(book["name"]),
        "annotations.md",
    )


@app.route("/book/<book_id>/annotations/add", methods=["POST"])
def add_annotation(book_id: str):
    db = get_db()
    if not db.execute("SELECT id FROM books WHERE id = ?", (book_id,)).fetchone():
        abort(404)
    text = request.form.get("text", "").strip()
    page_str = request.form.get("page", "").strip()
    page = int(page_str) if page_str.isdigit() else None
    annotation_date = request.form.get("date", "").strip() or None
    if text:
        cursor = db.execute(
            "INSERT INTO annotations (book_id, text, page, date) VALUES (?, ?, ?, ?)",
            (book_id, text, page, annotation_date),
        )
        db.commit()
        if _annotation_wants_json():
            return jsonify({"ok": True, "id": cursor.lastrowid})
    elif _annotation_wants_json():
        return jsonify({"ok": False, "error": "Annotation text is required."}), 400
    return redirect(url_for("book_detail", book_id=book_id, _anchor="annotations"))


@app.route("/book/<book_id>/annotations/<int:aid>/edit", methods=["POST"])
def edit_annotation(book_id: str, aid: int):
    db = get_db()
    text = request.form.get("text", "").strip()
    page_str = request.form.get("page", "").strip()
    page = int(page_str) if page_str.isdigit() else None
    annotation_date = request.form.get("date", "").strip() or None
    if text:
        cursor = db.execute(
            "UPDATE annotations SET text = ?, page = ?, date = ? WHERE id = ? AND book_id = ?",
            (text, page, annotation_date, aid, book_id),
        )
        db.commit()
        if _annotation_wants_json():
            if cursor.rowcount == 0:
                return jsonify({"ok": False, "error": "Annotation not found."}), 404
            return jsonify({"ok": True, "id": aid})
    elif _annotation_wants_json():
        return jsonify({"ok": False, "error": "Annotation text is required."}), 400
    return redirect(url_for("book_detail", book_id=book_id, _anchor="annotations"))


@app.route("/book/<book_id>/annotations/<int:aid>/delete", methods=["POST"])
def delete_annotation(book_id: str, aid: int):
    db = get_db()
    db.execute("DELETE FROM annotations WHERE id = ? AND book_id = ?", (aid, book_id))
    db.commit()
    return redirect(url_for("book_detail", book_id=book_id, _anchor="annotations"))


# ── Words ──

@app.route("/book/<book_id>/words/add", methods=["POST"])
def add_word(book_id: str):
    db = get_db()
    if not db.execute("SELECT id FROM books WHERE id = ?", (book_id,)).fetchone():
        abort(404)
    word = request.form.get("word", "").strip()
    definition = sanitize_html(request.form.get("definition", "").strip())
    synonyms = request.form.get("synonyms", "").strip()
    translation = request.form.get("translation", "").strip()
    translation_language = request.form.get("translation_language", "").strip()
    if not translation:
        translation_language = ""
    elif not translation_language:
        if _annotation_wants_json():
            return jsonify({
                "ok": False,
                "error": "Choose a translation language before saving a translated word.",
            }), 400
        flash("Choose a translation language before saving a translated word.", "error")
        return redirect(url_for("book_detail", book_id=book_id, _anchor="words"))
    if not word or not definition:
        if _annotation_wants_json():
            return jsonify({"ok": False, "error": "Word and definition are required."}), 400
        return redirect(url_for("book_detail", book_id=book_id, _anchor="words"))
    cursor = db.execute(
        "INSERT INTO words (book_id, word, definition, synonyms, translation, translation_language) VALUES (?, ?, ?, ?, ?, ?)",
        (book_id, word, definition, synonyms, translation, translation_language),
    )
    db.commit()
    if _annotation_wants_json():
        return jsonify({"ok": True, "id": cursor.lastrowid})
    return redirect(url_for("book_detail", book_id=book_id, _anchor="words"))


@app.route("/book/<book_id>/words/<int:wid>/edit", methods=["POST"])
def edit_word(book_id: str, wid: int):
    db = get_db()
    return_to_dashboard = request.form.get("return_to", "").strip() == "dashboard"
    redirect_target = (
        url_for("dashboard")
        if return_to_dashboard
        else url_for("book_detail", book_id=book_id, _anchor="words")
    )
    word = request.form.get("word", "").strip()
    definition = sanitize_html(request.form.get("definition", "").strip())
    synonyms = request.form.get("synonyms", "").strip()
    translation = request.form.get("translation", "").strip()
    translation_language = request.form.get("translation_language", "").strip()
    if not translation:
        translation_language = ""
    elif not translation_language:
        flash("Choose a translation language before saving a translated word.", "error")
        return redirect(redirect_target)
    if word:
        db.execute(
            "UPDATE words SET word = ?, definition = ?, synonyms = ?, translation = ?, translation_language = ? WHERE id = ? AND book_id = ?",
            (word, definition, synonyms, translation, translation_language, wid, book_id),
        )
        db.commit()
    return redirect(redirect_target)


@app.route("/book/<book_id>/words/<int:wid>/delete", methods=["POST"])
def delete_word(book_id: str, wid: int):
    db = get_db()
    db.execute("DELETE FROM words WHERE id = ? AND book_id = ?", (wid, book_id))
    db.commit()
    return redirect(url_for("book_detail", book_id=book_id, _anchor="words"))


@app.route("/book/<book_id>/characters/add", methods=["POST"])
def add_character(book_id: str):
    db = get_db()
    if not db.execute("SELECT id FROM books WHERE id = ?", (book_id,)).fetchone():
        abort(404)

    name = request.form.get("name", "").strip()
    description = request.form.get("description", "").strip()
    biography = request.form.get("biography", "").strip()
    deceased = 1 if request.form.get("deceased") == "1" else 0
    if not name:
        if _annotation_wants_json():
            return jsonify({"ok": False, "error": "Character name is required."}), 400
        return redirect(url_for("book_detail", book_id=book_id, _anchor="characters"))
    importance, roles, validation_error = _character_form_values()
    if validation_error:
        if _annotation_wants_json():
            return jsonify({"ok": False, "error": validation_error}), 400
        return redirect(url_for("book_detail", book_id=book_id, _anchor="characters"))
    portrait_uploads, portrait_error = _character_portrait_upload_values()
    if portrait_error:
        if _annotation_wants_json():
            return jsonify({"ok": False, "error": portrait_error}), 400
        flash(portrait_error, "error")
        return redirect(url_for("book_detail", book_id=book_id, _anchor="characters"))

    next_order = db.execute(
        "SELECT COALESCE(MAX(display_order), -1) + 1 AS next_order "
        "FROM characters WHERE book_id = ?",
        (book_id,),
    ).fetchone()["next_order"]
    cursor = db.execute(
        "INSERT INTO characters (book_id, display_order, name, description, biography, importance, roles, deceased, "
        "has_portrait, portrait_hash, portrait_thumb) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, '', NULL)",
        (
            book_id, next_order, name, description, biography, importance, json.dumps(roles), deceased,
        ),
    )
    character_id = int(cursor.lastrowid)
    created_files, removed_ids = _apply_character_portrait_form(
        db, character_id, portrait_uploads
    )
    db.commit()
    for portrait_id, portrait_blob in created_files:
        _save_image_file(_character_portrait_path(portrait_id), portrait_blob)
    for portrait_id in removed_ids:
        _delete_image_file(_character_portrait_path(portrait_id))
    row = db.execute(
        "SELECT id, display_order, name, description, biography, importance, roles, deceased, has_portrait, portrait_hash FROM characters "
        "WHERE id = ? AND book_id = ?",
        (character_id, book_id),
    ).fetchone()
    if _annotation_wants_json():
        saved_character = [_character_from_row(row)]
        _attach_character_portraits(db, saved_character)
        return jsonify({"ok": True, "character": saved_character[0]})
    return redirect(url_for("book_detail", book_id=book_id, _anchor=f"character-{character_id}"))


@app.route("/book/<book_id>/characters/reorder", methods=["POST"])
def reorder_characters(book_id: str):
    db = get_db()
    if not db.execute("SELECT id FROM books WHERE id = ?", (book_id,)).fetchone():
        abort(404)

    payload = request.get_json(silent=True)
    character_ids = payload.get("character_ids") if isinstance(payload, dict) else None
    if character_ids is None:
        character_ids = request.form.getlist("character_ids[]") or request.form.getlist("character_ids")
    if not isinstance(character_ids, list):
        character_ids = list(character_ids) if character_ids else []

    try:
        ordered_ids = [int(character_id) for character_id in character_ids]
    except (TypeError, ValueError):
        ordered_ids = []

    current_ids = {
        row["id"]
        for row in db.execute("SELECT id FROM characters WHERE book_id = ?", (book_id,)).fetchall()
    }
    if len(ordered_ids) != len(set(ordered_ids)) or set(ordered_ids) != current_ids:
        if _annotation_wants_json():
            return jsonify({"ok": False, "error": "Invalid character order."}), 400
        return redirect(url_for("book_detail", book_id=book_id, _anchor="characters"))

    for display_order, character_id in enumerate(ordered_ids):
        db.execute(
            "UPDATE characters SET display_order = ? WHERE id = ? AND book_id = ?",
            (display_order, character_id, book_id),
        )
    db.commit()
    if _annotation_wants_json():
        return jsonify({"ok": True})
    return redirect(url_for("book_detail", book_id=book_id, _anchor="characters"))


@app.route(
    "/book/<book_id>/characters/<int:cid>/portraits/<int:portrait_id>/primary",
    methods=["POST"],
)
def set_character_primary_portrait(book_id: str, cid: int, portrait_id: int):
    db = get_db()
    if not db.execute(
        "SELECT id FROM characters WHERE id = ? AND book_id = ?",
        (cid, book_id),
    ).fetchone():
        if _annotation_wants_json():
            return jsonify({"ok": False, "error": "Character not found."}), 404
        abort(404)

    portrait = db.execute(
        "SELECT id, portrait_hash FROM character_portraits "
        "WHERE id = ? AND character_id = ?",
        (portrait_id, cid),
    ).fetchone()
    if not portrait:
        if _annotation_wants_json():
            return jsonify({"ok": False, "error": "Portrait not found."}), 404
        abort(404)

    _sync_character_primary_portrait(db, cid, portrait_id)
    db.commit()
    if _annotation_wants_json():
        return jsonify({
            "ok": True,
            "portrait_id": portrait_id,
            "portrait_hash": portrait["portrait_hash"] or "",
        })
    return redirect(url_for("book_detail", book_id=book_id, _anchor=f"character-{cid}"))


@app.route("/book/<book_id>/characters/<int:cid>/edit", methods=["POST"])
def edit_character(book_id: str, cid: int):
    db = get_db()
    if not db.execute(
        "SELECT id FROM characters WHERE id = ? AND book_id = ?",
        (cid, book_id),
    ).fetchone():
        if _annotation_wants_json():
            return jsonify({"ok": False, "error": "Character not found."}), 404
        abort(404)

    name = request.form.get("name", "").strip()
    description = request.form.get("description", "").strip()
    biography = request.form.get("biography", "").strip()
    deceased = 1 if request.form.get("deceased") == "1" else 0
    if not name:
        if _annotation_wants_json():
            return jsonify({"ok": False, "error": "Character name is required."}), 400
        return redirect(url_for("book_detail", book_id=book_id, _anchor="characters"))
    importance, roles, validation_error = _character_form_values()
    if validation_error:
        if _annotation_wants_json():
            return jsonify({"ok": False, "error": validation_error}), 400
        return redirect(url_for("book_detail", book_id=book_id, _anchor="characters"))
    portrait_uploads, portrait_error = _character_portrait_upload_values()
    if portrait_error:
        if _annotation_wants_json():
            return jsonify({"ok": False, "error": portrait_error}), 400
        flash(portrait_error, "error")
        return redirect(url_for("book_detail", book_id=book_id, _anchor=f"character-{cid}"))

    cursor = db.execute(
        "UPDATE characters SET name = ?, description = ?, biography = ?, importance = ?, roles = ?, deceased = ? "
        "WHERE id = ? AND book_id = ?",
        (name, description, biography, importance, json.dumps(roles), deceased, cid, book_id),
    )
    if cursor.rowcount == 0:
        if _annotation_wants_json():
            return jsonify({"ok": False, "error": "Character not found."}), 404
        abort(404)
    created_files, removed_ids = _apply_character_portrait_form(
        db, cid, portrait_uploads
    )
    db.commit()
    for portrait_id, portrait_blob in created_files:
        _save_image_file(_character_portrait_path(portrait_id), portrait_blob)
    for portrait_id in removed_ids:
        _delete_image_file(_character_portrait_path(portrait_id))
    row = db.execute(
        "SELECT id, display_order, name, description, biography, importance, roles, deceased, has_portrait, portrait_hash FROM characters "
        "WHERE id = ? AND book_id = ?",
        (cid, book_id),
    ).fetchone()
    if _annotation_wants_json():
        saved_character = [_character_from_row(row)]
        _attach_character_portraits(db, saved_character)
        return jsonify({"ok": True, "character": saved_character[0]})
    return redirect(url_for("book_detail", book_id=book_id, _anchor=f"character-{cid}"))


@app.route("/book/<book_id>/characters/<int:cid>/delete", methods=["POST"])
def delete_character(book_id: str, cid: int):
    db = get_db()
    portrait_ids = [
        row["id"]
        for row in db.execute(
            "SELECT p.id FROM character_portraits p "
            "JOIN characters c ON c.id = p.character_id "
            "WHERE c.id = ? AND c.book_id = ?",
            (cid, book_id),
        ).fetchall()
    ]
    db.execute("DELETE FROM characters WHERE id = ? AND book_id = ?", (cid, book_id))
    db.commit()
    for portrait_id in portrait_ids:
        _delete_image_file(_character_portrait_path(portrait_id))
    return redirect(url_for("book_detail", book_id=book_id, _anchor="characters"))


# ── Bookly PDF Import ──

def _parse_bookly_pdf(pdf_bytes: bytes) -> dict:
    """Parse a Bookly summary PDF and extract quotes, annotations, and words."""
    import pdfplumber
    result: dict = {"quotes": [], "annotations": [], "words": []}

    pdf = pdfplumber.open(io.BytesIO(pdf_bytes))
    full_text = ""
    for page in pdf.pages:
        text = page.extract_text(layout=True)
        if text:
            full_text += text + "\n"
    pdf.close()

    # Collapse lines: join continuation lines (those not starting with p.\d+ •)
    lines = full_text.split("\n")
    clean_lines: list[str] = []
    for raw in lines:
        stripped = raw.strip()
        if not stripped:
            clean_lines.append("")
            continue
        clean_lines.append(stripped)

    text_block = "\n".join(clean_lines)

    # Find sections by headers
    import re
    annotations_header = re.search(r"My\s+(?:thoughts|annotations)\s+about\s+this\s+book", text_block, re.IGNORECASE)
    quotes_header = re.search(r"Quotes\s+I\s+liked\s+the\s+most", text_block, re.IGNORECASE)
    words_header = re.search(r"New\s+words\s+I\s+learned", text_block, re.IGNORECASE)

    # Determine section boundaries
    headers = []
    if annotations_header:
        headers.append(("annotations", annotations_header.start()))
    if quotes_header:
        headers.append(("quotes", quotes_header.start()))
    if words_header:
        headers.append(("words", words_header.start()))
    headers.sort(key=lambda x: x[1])

    sections: dict[str, str] = {}
    for i, (name, start) in enumerate(headers):
        # Find end of header line
        header_end = text_block.index("\n", start) if "\n" in text_block[start:] else len(text_block)
        # Section content goes until next section or end
        if i + 1 < len(headers):
            end = headers[i + 1][1]
        else:
            end = len(text_block)
        sections[name] = text_block[header_end:end].strip()

    # Parse annotations and quotes (same format: p.NUMBER • text)
    page_entry_re = re.compile(r"p\.(\d+)\s*[•·]\s*")
    # Quotation marks to strip from beginning/end of extracted quotes
    _quote_marks = '\'\"«»""''‹›„‟‚‛「」『』'

    for section_name in ("annotations", "quotes"):
        if section_name not in sections:
            continue
        section_text = sections[section_name]
        entries: list[dict] = []

        # Split by p.NUMBER • pattern
        parts = page_entry_re.split(section_text)
        # parts = [pre_text, page1, text1, page2, text2, ...]
        if len(parts) >= 3:
            for j in range(1, len(parts), 2):
                page_num = int(parts[j])
                entry_text = parts[j + 1].strip() if j + 1 < len(parts) else ""
                # Clean up: remove excessive whitespace from PDF extraction
                entry_text = re.sub(r"\s+", " ", entry_text).strip()
                # Strip leading/trailing quotation marks (Bookly wraps quotes)
                if section_name == "quotes":
                    entry_text = entry_text.strip(_quote_marks).strip()
                if entry_text:
                    entries.append({"text": entry_text, "page": page_num})

        result[section_name] = entries

    # Parse words section
    if "words" in sections:
        section_text = sections["words"]
        word_lines = section_text.split("\n")

        current_word = None
        current_def_lines: list[str] = []

        for line in word_lines:
            stripped = line.strip()
            if not stripped:
                continue

            # Heuristic: a word line is short (typically 1-3 words),
            # starts lowercase, and doesn't look like a definition continuation.
            # Definition lines often start with a number+period (Spanish dict style),
            # an article, uppercase, or "Definition:".
            is_likely_word = (
                len(stripped.split()) <= 4
                and not re.match(r"^\d+\.", stripped)
                and not stripped.startswith("Definition:")
                and not stripped.startswith("Sin.:")
                and len(stripped) < 50
                and not re.match(r"^(a |an |the |to )", stripped, re.IGNORECASE)
                and stripped[0].islower()
            )

            if is_likely_word and current_word is not None:
                # Save previous word
                definition = " ".join(current_def_lines).strip()
                definition = re.sub(r"\s+", " ", definition)
                if definition:
                    result["words"].append({"word": current_word, "definition": definition})
                current_word = stripped
                current_def_lines = []
            elif is_likely_word and current_word is None:
                current_word = stripped
                current_def_lines = []
            else:
                if current_word is not None:
                    current_def_lines.append(stripped)

        # Don't forget the last word
        if current_word is not None:
            definition = " ".join(current_def_lines).strip()
            definition = re.sub(r"\s+", " ", definition)
            if definition:
                result["words"].append({"word": current_word, "definition": definition})

    return result


@app.route("/book/<book_id>/import-bookly", methods=["POST"])
def import_bookly(book_id: str):
    db = get_db()
    book = db.execute("SELECT id FROM books WHERE id = ?", (book_id,)).fetchone()
    if not book:
        abort(404)

    pdf_file = request.files.get("bookly_pdf")
    if not pdf_file or not pdf_file.filename:
        flash("No PDF file selected.", "error")
        return redirect(url_for("edit_metadata", book_id=book_id))

    clear_existing = request.form.get("clear_existing") == "1"

    try:
        pdf_bytes = pdf_file.read()
        parsed = _parse_bookly_pdf(pdf_bytes)
    except Exception as e:
        flash(f"Failed to parse Bookly PDF: {e}", "error")
        return redirect(url_for("edit_metadata", book_id=book_id))

    if clear_existing:
        db.execute("DELETE FROM quotes WHERE book_id = ?", (book_id,))
        db.execute("DELETE FROM annotations WHERE book_id = ?", (book_id,))
        db.execute("DELETE FROM words WHERE book_id = ?", (book_id,))

    for q in parsed["quotes"]:
        db.execute("INSERT INTO quotes (book_id, text, page) VALUES (?, ?, ?)",
                   (book_id, q["text"], q.get("page")))
    for annotation in parsed["annotations"]:
        db.execute("INSERT INTO annotations (book_id, text, page) VALUES (?, ?, ?)",
                   (book_id, annotation["text"], annotation.get("page")))
    for w in parsed["words"]:
        db.execute("INSERT INTO words (book_id, word, definition) VALUES (?, ?, ?)",
                   (book_id, w["word"], w["definition"]))
    db.commit()

    counts = f"{len(parsed['quotes'])} quotes, {len(parsed['annotations'])} annotations, {len(parsed['words'])} words"
    flash(f"Bookly import complete: {counts}.", "success")
    return redirect(url_for("book_detail", book_id=book_id))


# ═══════════════════════════════════════════════════════════════════════════
# Routes – Metadata editing
# ═══════════════════════════════════════════════════════════════════════════

@app.route("/book/<book_id>/classification", methods=["POST"])
def save_classification(book_id: str):
    db = get_db()
    book = db.execute("SELECT id, work_id FROM books WHERE id = ?", (book_id,)).fetchone()
    if not book:
        abort(404)

    values = {
        field: _normalize_taxonomy_values(request.form.get(field, ""))
        for field in TAXONOMY_FIELD_NAMES
    }
    if book["work_id"]:
        _set_work_taxonomy(db, book["work_id"], values)
    else:
        _set_book_taxonomy(db, book_id, values)
    db.commit()
    return jsonify({"ok": True})


@app.route("/book/<book_id>/classification/clear", methods=["POST"])
def clear_classification(book_id: str):
    db = get_db()
    book = db.execute("SELECT id, work_id FROM books WHERE id = ?", (book_id,)).fetchone()
    if not book:
        abort(404)

    empty_classification = {field: "" for field in TAXONOMY_FIELD_NAMES}
    if book["work_id"]:
        _set_work_taxonomy(db, book["work_id"], empty_classification)
    else:
        _set_book_taxonomy(db, book_id, empty_classification)
    db.commit()
    flash("Book classification cleared.", "success")
    return redirect(url_for("book_detail", book_id=book_id))


@app.route("/book/<book_id>/edit", methods=["GET", "POST"])
def edit_metadata(book_id: str):
    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf, lp = _lib_filter(lib_ids)
    lf_b, lp_b = _lib_filter(lib_ids, "b.library_id")
    book = db.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
    if not book:
        abort(404)
    info = _apply_work_taxonomy(db, book)
    shared_work_id = book["work_id"]
    for field in TAXONOMY_FIELD_NAMES:
        info[field] = _normalize_taxonomy_values(info.get(field))

    if request.method == "POST":
        text_fields = (
            "name", "subtitle", "author", "language", "original_title",
            "original_language", "original_publication_date",
            "publication_date", "isbn", "publisher",
            "summary", "translator", "illustrator", "editor",
            "foreword_author", "epilogue_author", "contributing_author", "status",
            "format", "binding", "audio_format",
        )
        for field in text_fields:
            value = request.form.get(field, "").strip()
            info[field] = _normalize_taxonomy_values(value) if field in TAXONOMY_FIELD_NAMES else value
        info["summary"] = sanitize_html(info["summary"])
        if info["format"] != "paper":
            info["binding"] = ""
        if info["format"] != "audiobook":
            info["audio_format"] = ""
        # Library move
        new_lib_id = request.form.get("library_id", "").strip()
        if new_lib_id and new_lib_id.isdigit():
            info["library_id"] = int(new_lib_id)
        pages_str = request.form.get("pages", "0").strip()
        info["pages"] = int(pages_str) if pages_str.isdigit() else 0
        starting_page_str = request.form.get("starting_page", "0").strip()
        info["starting_page"] = int(starting_page_str) if starting_page_str.isdigit() else 0

        # Total time (audiobook)
        if info["format"] == "audiobook":
            tth = int(request.form.get("total_time_hours", "0").strip() or 0)
            ttm = int(request.form.get("total_time_minutes", "0").strip() or 0)
            tts = int(request.form.get("total_time_seconds", "0").strip() or 0)
            info["total_time_seconds"] = tth * 3600 + ttm * 60 + tts
            info["pages"] = 0
            info["starting_page"] = 0
        else:
            info["total_time_seconds"] = None

        source_type = request.form.get("source_type", "").strip()
        info["source_type"] = source_type
        is_gift = 1 if request.form.get("is_gift") else 0
        info["is_gift"] = is_gift if source_type == "owned" else 0
        if source_type == "owned":
            info["purchase_date"] = request.form.get("purchase_date", "").strip()
            info["source_id"] = request.form.get("source_id", "").strip()
            info["purchase_price"] = request.form.get("purchase_price", "").strip() if not is_gift else ""
            info["borrowed_start"] = ""
            info["borrowed_end"] = ""
        elif source_type == "borrowed":
            info["is_gift"] = 0
            info["source_id"] = request.form.get("source_id", "").strip()
            info["borrowed_start"] = request.form.get("borrowed_start", "").strip()
            info["borrowed_end"] = request.form.get("borrowed_end", "").strip()
            info["purchase_date"] = ""
            info["purchase_price"] = ""
        else:
            info["is_gift"] = 0
            info["source_id"] = ""
            info["purchase_date"] = ""
            info["purchase_price"] = ""
            info["borrowed_start"] = ""
            info["borrowed_end"] = ""

        # Handle series (many-to-many)
        series_names = request.form.getlist("series_name[]")
        series_indexes = request.form.getlist("series_index[]")
        # Clear old links for this book
        db.execute("DELETE FROM book_series WHERE book_id = ?", (book_id,))
        for s_name, s_idx in zip(series_names, series_indexes):
            s_name = s_name.strip()
            s_idx = s_idx.strip()
            if not s_name:
                continue
            existing = db.execute(
                f"SELECT id FROM series WHERE name = ? AND {lf}",
                (s_name,) + lp
            ).fetchone()
            if existing:
                sid = existing["id"]
            else:
                db.execute("INSERT INTO series (name, library_id) VALUES (?, ?)",
                           (s_name, info["library_id"]))
                db.commit()
                sid = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            db.execute(
                "INSERT OR IGNORE INTO book_series (book_id, series_id, series_index) VALUES (?, ?, ?)",
                (book_id, sid, s_idx)
            )

        db.execute("""
            UPDATE books SET
                name=?, subtitle=?, author=?, slug=?, language=?, original_title=?,
                original_language=?, original_publication_date=?,
                publication_date=?, isbn=?, pages=?, starting_page=?,
                publisher=?, genres=?, subgenres=?, forms=?, themes=?, settings=?, historical_periods=?,
                subjects=?, audiences=?, tags=?, summary=?, translator=?, illustrator=?,
                editor=?, foreword_author=?, epilogue_author=?, contributing_author=?, status=?,
                source_type=?, source_id=?, purchase_date=?, purchase_price=?,
                borrowed_start=?, borrowed_end=?, is_gift=?,
                format=?, binding=?, audio_format=?, total_time_seconds=?,
                library_id=?
            WHERE id=?
        """, (
            info["name"], info["subtitle"], info["author"], _slugify(info["name"]),
            info["language"], info["original_title"],
            info["original_language"], info["original_publication_date"],
            info["publication_date"], info["isbn"],
            info["pages"], info["starting_page"],
            info["publisher"],
            *([""] * len(TAXONOMY_FIELD_NAMES) if shared_work_id else [info[field] for field in TAXONOMY_FIELD_NAMES]),
            info["tags"], info["summary"],
            info["translator"], info["illustrator"],
            info["editor"], info["foreword_author"], info["epilogue_author"],
            info["contributing_author"], info["status"],
            info["source_type"], info["source_id"],
            info["purchase_date"], info["purchase_price"],
            info["borrowed_start"], info["borrowed_end"],
            info["is_gift"],
            info["format"], info["binding"], info["audio_format"],
            info["total_time_seconds"],
            info["library_id"],
            book_id,
        ))
        if shared_work_id:
            _set_work_taxonomy(
                db,
                shared_work_id,
                {field: info[field] for field in TAXONOMY_FIELD_NAMES},
            )
        db.commit()

        # Sync reading status with book status
        new_status = info["status"]
        current_rid = _get_current_reading_id(db, book_id)
        db.execute("UPDATE readings SET status = ? WHERE id = ?", (new_status, current_rid))
        db.commit()

        # Handle cover upload
        cover_file = request.files.get("cover")
        if cover_file and cover_file.filename:
            cover_blob = cover_file.read()
            palette = _extract_cover_palette(cover_blob)
            cover_color = palette[0] if palette else "#888888"
            cover_hash = hashlib.md5(cover_blob).hexdigest()[:12]
            cover_thumb = _generate_thumbnail(cover_blob)
            db.execute(
                "UPDATE books SET has_cover = 1, cover_color = ?, cover_palette = ?, cover_hash = ?, cover_thumb = ? WHERE id = ?",
                (cover_color, json.dumps(palette), cover_hash, cover_thumb, book_id),
            )
            db.commit()
            _save_image_file(_cover_path(book_id), cover_blob)
        else:
            # No new cover — check if user selected a different color
            selected_color = request.form.get("cover_color", "").strip()
            if selected_color:
                db.execute("UPDATE books SET cover_color = ? WHERE id = ?",
                           (selected_color, book_id))
                db.commit()

        flash("Book metadata updated.", "success")
        return redirect(url_for("book_detail", book_id=book_id))

    sources = db.execute("SELECT * FROM sources ORDER BY name").fetchall()
    sources = [dict(s) for s in sources]
    purchase_sources = [s for s in sources if s["type"] in PURCHASE_SOURCE_TYPES]
    borrow_sources = [s for s in sources if s["type"] in BORROW_SOURCE_TYPES]
    gift_sources = [s for s in sources if s["type"] in GIFT_SOURCE_TYPES]
    languages = _collect_languages()
    suggestions = _collect_field_values(
        "author", *TAXONOMY_FIELD_NAMES, "publisher",
        "translator", "illustrator", "editor", "foreword_author",
        "epilogue_author", "contributing_author",
    )
    # Parse cover palette for the color picker
    cover_palette = []
    try:
        cover_palette = json.loads(info.get("cover_palette") or "[]")
    except (json.JSONDecodeError, TypeError):
        pass

    # Fetch all series for autocomplete and current book's series
    all_series = [dict(r) for r in db.execute(
        f"SELECT id, name FROM series WHERE {lf} ORDER BY name COLLATE NOCASE", lp
    ).fetchall()]
    book_series_entries = [dict(r) for r in db.execute("""
        SELECT s.name, bs.series_index
        FROM book_series bs
        JOIN series s ON s.id = bs.series_id
        WHERE bs.book_id = ?
        ORDER BY s.name COLLATE NOCASE
    """, (book_id,)).fetchall()]

    return render_template("edit_metadata.html", book_id=book_id, info=info,
                           purchase_sources=purchase_sources, borrow_sources=borrow_sources,
                           gift_sources=gift_sources,
                           languages=languages, suggestions=suggestions,
                           cover_palette=cover_palette,
                           all_series=all_series, book_series_entries=book_series_entries,
                           taxonomy_fields=TAXONOMY_FIELDS,
                           is_secondary_edition=bool(info.get("work_id") and not info.get("is_primary_edition")))


# ═══════════════════════════════════════════════════════════════════════════
# Routes – Finish plan
# ═══════════════════════════════════════════════════════════════════════════

@app.route("/book/<book_id>/finish-plan", methods=["POST"])
def save_finish_plan(book_id: str):
    db = get_db()
    book = db.execute(
        "SELECT id, finish_plan_mode FROM books WHERE id = ?", (book_id,)
    ).fetchone()
    if not book:
        abort(404)

    finish_plan_mode = _normalize_finish_plan_mode(
        request.form.get("finish_plan_mode", book["finish_plan_mode"])
    )
    expected_finish_date = ""
    if not request.form.get("clear"):
        expected_finish_date = _normalize_input_date(request.form.get("expected_finish_date", ""))
    if expected_finish_date:
        try:
            target_date = date.fromisoformat(expected_finish_date)
        except ValueError:
            flash("Invalid expected finish date.", "error")
            return redirect(url_for("book_detail", book_id=book_id, _anchor="finish-plan"))
        if target_date < date.today():
            flash("Expected finish date cannot be in the past.", "error")
            return redirect(url_for("book_detail", book_id=book_id, _anchor="finish-plan"))

    db.execute(
        "UPDATE books SET expected_finish_date = ?, finish_plan_mode = ? WHERE id = ?",
        (expected_finish_date, finish_plan_mode, book_id),
    )
    db.commit()
    flash("Expected finish date updated." if expected_finish_date else "Expected finish date cleared.", "success")
    return redirect(url_for("book_detail", book_id=book_id, _anchor="finish-plan"))


# ═══════════════════════════════════════════════════════════════════════════
# Routes – Session CRUD
# ═══════════════════════════════════════════════════════════════════════════

@app.route("/book/<book_id>/sessions/add", methods=["POST"])
def add_session(book_id: str):
    db = get_db()
    book = db.execute("SELECT id, format FROM books WHERE id = ?", (book_id,)).fetchone()
    if not book:
        abort(404)

    book_fmt = book["format"] or "paper"
    requested_reading_id = request.form.get("reading_id", "").strip()
    if requested_reading_id:
        try:
            requested_reading_id = int(requested_reading_id)
        except ValueError:
            flash("Invalid reading.", "error")
            return redirect(url_for("book_detail", book_id=book_id, _anchor="add-session"))
        reading = db.execute(
            "SELECT id, status FROM readings WHERE id = ? AND book_id = ?",
            (requested_reading_id, book_id),
        ).fetchone()
        if not reading or reading["status"] != "reading":
            flash("This reading is not currently in progress.", "error")
            return redirect(url_for("book_detail", book_id=book_id, _anchor="add-session"))
        reading_id = reading["id"]
    else:
        reading_id = _get_current_reading_id(db, book_id)

    date = _normalize_input_date(request.form.get("date", ""))
    try:
        hours_val = int(request.form.get("hours", "0").strip() or 0)
        minutes_val = int(request.form.get("minutes", "0").strip() or 0)
        seconds_val = int(request.form.get("seconds", "0").strip() or 0)
    except ValueError:
        flash("Invalid numeric input.", "error")
        return redirect(url_for("book_detail", book_id=book_id, _anchor="add-session"))

    dur_seconds = hours_val * 3600 + minutes_val * 60 + seconds_val

    if book_fmt == "audiobook":
        db.execute(
            "INSERT INTO sessions (book_id, date, pages, duration_seconds, reading_id) VALUES (?,?,0,?,?)",
            (book_id, date, dur_seconds, reading_id),
        )
    elif book_fmt == "ebook":
        try:
            pct_val = float(request.form.get("progress_pct", "0").strip() or 0)
        except ValueError:
            pct_val = 0.0
        pct_val = max(0.0, min(pct_val, 100.0))
        db.execute(
            "INSERT INTO sessions (book_id, date, pages, duration_seconds, reading_id, progress_pct) VALUES (?,?,0,?,?,?)",
            (book_id, date, dur_seconds, reading_id, pct_val),
        )
    else:
        try:
            pages_val = int(request.form.get("pages", "0").strip() or 0)
        except ValueError:
            pages_val = 0
        start_page_val = _parse_optional_page(request.form.get("start_page", ""))
        end_page_val = _parse_optional_page(request.form.get("end_page", ""))
        db.execute(
            "INSERT INTO sessions (book_id, date, pages, duration_seconds, reading_id, start_page, end_page) VALUES (?,?,?,?,?,?,?)",
            (book_id, date, pages_val, dur_seconds, reading_id, start_page_val, end_page_val),
        )
    db.commit()
    flash("Reading session added.", "success")
    return redirect(url_for("book_detail", book_id=book_id, _anchor="add-session"))


@app.route("/book/<book_id>/sessions/<int:idx>/edit", methods=["POST"])
def edit_session(book_id: str, idx: int):
    db = get_db()
    row = db.execute("SELECT id FROM sessions WHERE id = ? AND book_id = ?", (idx, book_id)).fetchone()
    if not row:
        abort(404)

    book_row = db.execute("SELECT format FROM books WHERE id = ?", (book_id,)).fetchone()
    book_fmt = (book_row["format"] if book_row else "paper") or "paper"
    date = _normalize_input_date(request.form.get("date", ""))
    try:
        hours_val = int(request.form.get("hours", "0").strip() or 0)
        minutes_val = int(request.form.get("minutes", "0").strip() or 0)
        seconds_val = int(request.form.get("seconds", "0").strip() or 0)
    except ValueError:
        flash("Invalid numeric input.", "error")
        return redirect(url_for("book_detail", book_id=book_id, _anchor="add-session"))

    dur_seconds = hours_val * 3600 + minutes_val * 60 + seconds_val

    if book_fmt == "audiobook":
        db.execute(
            "UPDATE sessions SET date=?, pages=0, duration_seconds=?, progress_pct=NULL WHERE id=?",
            (date, dur_seconds, idx),
        )
    elif book_fmt == "ebook":
        try:
            pct_val = float(request.form.get("progress_pct", "0").strip() or 0)
        except ValueError:
            pct_val = 0.0
        pct_val = max(0.0, min(pct_val, 100.0))
        db.execute(
            "UPDATE sessions SET date=?, pages=0, duration_seconds=?, progress_pct=? WHERE id=?",
            (date, dur_seconds, pct_val, idx),
        )
    else:
        try:
            pages_val = int(request.form.get("pages", "0").strip() or 0)
        except ValueError:
            pages_val = 0
        start_page_raw = request.form.get("start_page", "").strip()
        end_page_raw = request.form.get("end_page", "").strip()
        if start_page_raw or end_page_raw:
            start_page_val = _parse_optional_page(start_page_raw)
            end_page_val = _parse_optional_page(end_page_raw)
            db.execute(
                "UPDATE sessions SET date=?, pages=?, duration_seconds=?, start_page=?, end_page=? WHERE id=?",
                (date, pages_val, dur_seconds, start_page_val, end_page_val, idx),
            )
        else:
            db.execute(
                "UPDATE sessions SET date=?, pages=?, duration_seconds=? WHERE id=?",
                (date, pages_val, dur_seconds, idx),
            )
    db.commit()
    flash("Reading session updated.", "success")
    return redirect(url_for("book_detail", book_id=book_id, _anchor="add-session"))


@app.route("/book/<book_id>/sessions/<int:idx>/delete", methods=["POST"])
def delete_session(book_id: str, idx: int):
    db = get_db()
    row = db.execute("SELECT id FROM sessions WHERE id = ? AND book_id = ?", (idx, book_id)).fetchone()
    if not row:
        abort(404)
    db.execute("DELETE FROM sessions WHERE id = ?", (idx,))
    db.commit()
    flash("Reading session deleted.", "success")
    return redirect(url_for("book_detail", book_id=book_id, _anchor="add-session"))


# ═══════════════════════════════════════════════════════════════════════════
# Routes – Period CRUD
# ═══════════════════════════════════════════════════════════════════════════

@app.route("/book/<book_id>/periods/add", methods=["POST"])
def add_reading_period(book_id: str):
    db = get_db()
    book = db.execute("SELECT id, format FROM books WHERE id = ?", (book_id,)).fetchone()
    if not book:
        abort(404)

    book_fmt = book["format"] or "paper"
    start_date = _normalize_input_date(request.form.get("start_date", ""))
    end_date = _normalize_input_date(request.form.get("end_date", ""))
    note = request.form.get("note", "").strip()

    reading_id = _get_current_reading_id(db, book_id)

    if book_fmt in ("audiobook", "ebook"):
        try:
            pct_val = float(request.form.get("progress_pct", "0").strip() or 0)
        except ValueError:
            pct_val = 0.0
        pct_val = max(0.0, min(pct_val, 100.0))
        try:
            hours_val = int(request.form.get("hours", "0").strip() or 0)
            minutes_val = int(request.form.get("minutes", "0").strip() or 0)
            seconds_val = int(request.form.get("seconds", "0").strip() or 0)
        except ValueError:
            hours_val = minutes_val = seconds_val = 0
        dur_seconds = hours_val * 3600 + minutes_val * 60 + seconds_val
        db.execute(
            "INSERT INTO periods (book_id, start_date, end_date, pages, note, reading_id, progress_pct, duration_seconds) VALUES (?,?,?,0,?,?,?,?)",
            (book_id, start_date, end_date, note, reading_id, pct_val, dur_seconds or None),
        )
    else:
        pages = request.form.get("pages", "0").strip()
        try:
            pages = int(pages)
            if pages < 1:
                pages = 1
        except ValueError:
            pages = 1
        db.execute(
            "INSERT INTO periods (book_id, start_date, end_date, pages, note, reading_id) VALUES (?,?,?,?,?,?)",
            (book_id, start_date, end_date, pages, note, reading_id),
        )
    db.commit()
    flash("Reading period added.", "success")
    return redirect(url_for("book_detail", book_id=book_id, _anchor="add-period"))


@app.route("/book/<book_id>/periods/<int:idx>/edit", methods=["POST"])
def edit_reading_period(book_id: str, idx: int):
    db = get_db()
    row = db.execute("SELECT id FROM periods WHERE id = ? AND book_id = ?", (idx, book_id)).fetchone()
    if not row:
        abort(404)

    book_row = db.execute("SELECT format FROM books WHERE id = ?", (book_id,)).fetchone()
    book_fmt = (book_row["format"] if book_row else "paper") or "paper"
    start_date = _normalize_input_date(request.form.get("start_date", ""))
    end_date = _normalize_input_date(request.form.get("end_date", ""))
    note = request.form.get("note", "").strip()

    if book_fmt in ("audiobook", "ebook"):
        try:
            pct_val = float(request.form.get("progress_pct", "0").strip() or 0)
        except ValueError:
            pct_val = 0.0
        pct_val = max(0.0, min(pct_val, 100.0))
        try:
            hours_val = int(request.form.get("hours", "0").strip() or 0)
            minutes_val = int(request.form.get("minutes", "0").strip() or 0)
            seconds_val = int(request.form.get("seconds", "0").strip() or 0)
        except ValueError:
            hours_val = minutes_val = seconds_val = 0
        dur_seconds = hours_val * 3600 + minutes_val * 60 + seconds_val
        db.execute(
            "UPDATE periods SET start_date=?, end_date=?, pages=0, note=?, progress_pct=?, duration_seconds=? WHERE id=?",
            (start_date, end_date, note, pct_val, dur_seconds or None, idx),
        )
    else:
        pages = request.form.get("pages", "0").strip()
        try:
            pages = int(pages)
            if pages < 1:
                pages = 1
        except ValueError:
            pages = 1
        db.execute(
            "UPDATE periods SET start_date=?, end_date=?, pages=?, note=? WHERE id=?",
            (start_date, end_date, pages, note, idx),
        )
    db.commit()
    flash("Reading period updated.", "success")
    return redirect(url_for("book_detail", book_id=book_id, _anchor="add-period"))


@app.route("/book/<book_id>/periods/<int:idx>/delete", methods=["POST"])
def delete_reading_period(book_id: str, idx: int):
    db = get_db()
    row = db.execute("SELECT id FROM periods WHERE id = ? AND book_id = ?", (idx, book_id)).fetchone()
    if not row:
        abort(404)
    db.execute("DELETE FROM periods WHERE id = ?", (idx,))
    db.commit()
    flash("Reading period deleted.", "success")
    return redirect(url_for("book_detail", book_id=book_id, _anchor="add-period"))


# ═══════════════════════════════════════════════════════════════════════════
# Routes – ISBN lookup
# ═══════════════════════════════════════════════════════════════════════════

@app.route("/api/isbn_lookup")
def isbn_lookup():
    """Look up book data by ISBN using the Open Library API."""
    original_isbn = request.args.get("isbn", "").strip()
    isbn = re.sub(r"[^0-9Xx]", "", original_isbn)
    if not isbn:
        return jsonify({"error": "No ISBN provided"}), 400

    # Try Open Library Books API
    ol_url = f"https://openlibrary.org/api/books?bibkeys=ISBN:{isbn}&format=json&jscmd=data"
    try:
        req = urllib.request.Request(ol_url, headers={"User-Agent": "Librarium/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, json.JSONDecodeError, OSError):
        return jsonify({"error": "Failed to reach Open Library"}), 502

    key = f"ISBN:{isbn}"
    if key not in data:
        return jsonify({"error": "ISBN not found"}), 404

    book = data[key]
    authors = "; ".join(a.get("name", "") for a in book.get("authors", []))
    publishers = ", ".join(p.get("name", "") for p in book.get("publishers", []))
    subjects = ", ".join(s.get("name", "") for s in book.get("subjects", [])[:5])
    pages = book.get("number_of_pages", 0)
    pub_date = book.get("publish_date", "")

    # Try to get cover image URL (large → medium → small)
    cover_url = ""
    cover = book.get("cover", {})
    cover_url = cover.get("large") or cover.get("medium") or cover.get("small") or ""

    result = {
        "title": book.get("title", ""),
        "subtitle": book.get("subtitle", ""),
        "author": authors,
        "publisher": publishers,
        "pages": pages,
        "isbn": original_isbn,
        "publication_date": pub_date,
        "subjects": subjects,
        "cover_url": cover_url,
    }
    return jsonify(result)


# ═══════════════════════════════════════════════════════════════════════════
# Routes – Add new book
# ═══════════════════════════════════════════════════════════════════════════

@app.route("/book/new", methods=["GET", "POST"])
def new_book():
    db = get_db()
    lib_ids = _get_selected_library_ids()
    lf, lp = _lib_filter(lib_ids)
    lf_b, lp_b = _lib_filter(lib_ids, "b.library_id")
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        author = request.form.get("author", "").strip()
        # Determine target library for the new book
        form_lib = request.form.get("library_id", "").strip()
        active_lib = int(form_lib) if form_lib and form_lib.isdigit() else (lib_ids[0] if lib_ids else 1)
        if not name:
            flash("Book name is required.", "error")
            return redirect(url_for("new_book"))

        book_id = str(uuid_module.uuid4())

        info: dict = {field: "" for field in TAXONOMY_FIELD_NAMES}
        for field in (
            "name", "subtitle", "author", "language", "original_title",
            "original_language", "original_publication_date",
            "publication_date", "isbn", "publisher",
            "summary", "translator", "illustrator", "editor",
            "foreword_author", "epilogue_author", "contributing_author", "status",
            "format", "binding", "audio_format",
        ):
            value = request.form.get(field, "").strip()
            info[field] = _normalize_taxonomy_values(value) if field in TAXONOMY_FIELD_NAMES else value
        info["summary"] = sanitize_html(info["summary"])
        if info["format"] != "paper":
            info["binding"] = ""
        if info["format"] != "audiobook":
            info["audio_format"] = ""
        pages_str = request.form.get("pages", "0").strip()
        info["pages"] = int(pages_str) if pages_str.isdigit() else 0
        starting_page_str = request.form.get("starting_page", "0").strip()
        info["starting_page"] = int(starting_page_str) if starting_page_str.isdigit() else 0

        # Total time (audiobook)
        if info["format"] == "audiobook":
            tth = int(request.form.get("total_time_hours", "0").strip() or 0)
            ttm = int(request.form.get("total_time_minutes", "0").strip() or 0)
            tts = int(request.form.get("total_time_seconds", "0").strip() or 0)
            info["total_time_seconds"] = tth * 3600 + ttm * 60 + tts
            info["pages"] = 0
            info["starting_page"] = 0
        else:
            info["total_time_seconds"] = None

        source_type = request.form.get("source_type", "").strip()
        info["source_type"] = source_type
        info["source_id"] = ""
        info["purchase_date"] = ""
        info["purchase_price"] = ""
        info["borrowed_start"] = ""
        info["borrowed_end"] = ""
        is_gift = 1 if request.form.get("is_gift") else 0
        info["is_gift"] = is_gift if source_type == "owned" else 0
        if source_type == "owned":
            info["purchase_date"] = request.form.get("purchase_date", "").strip()
            info["source_id"] = request.form.get("source_id", "").strip()
            info["purchase_price"] = request.form.get("purchase_price", "").strip() if not is_gift else ""
        elif source_type == "borrowed":
            info["is_gift"] = 0
            info["source_id"] = request.form.get("source_id", "").strip()
            info["borrowed_start"] = request.form.get("borrowed_start", "").strip()
            info["borrowed_end"] = request.form.get("borrowed_end", "").strip()

        if not info["status"]:
            info["status"] = "reading"

        # Handle cover
        has_cover = 0
        cover_blob = None
        cover_color = ""
        cover_palette_json = "[]"
        cover_hash = ""
        cover_thumb = None
        cover_file = request.files.get("cover")
        if cover_file and cover_file.filename:
            cover_blob = cover_file.read()
            has_cover = 1
            palette = _extract_cover_palette(cover_blob)
            cover_color = palette[0] if palette else "#888888"
            cover_palette_json = json.dumps(palette)
            cover_hash = hashlib.md5(cover_blob).hexdigest()[:12]
            cover_thumb = _generate_thumbnail(cover_blob)
        elif request.form.get("cover_url"):
            # Download cover from URL (ISBN lookup)
            try:
                cover_req = urllib.request.Request(
                    request.form["cover_url"],
                    headers={"User-Agent": "Librarium/1.0"},
                )
                with urllib.request.urlopen(cover_req, timeout=15) as cresp:
                    cover_blob = cresp.read()
                if cover_blob:
                    has_cover = 1
                    palette = _extract_cover_palette(cover_blob)
                    cover_color = palette[0] if palette else "#888888"
                    cover_palette_json = json.dumps(palette)
                    cover_hash = hashlib.md5(cover_blob).hexdigest()[:12]
                    cover_thumb = _generate_thumbnail(cover_blob)
            except (urllib.error.URLError, OSError):
                pass  # Cover download failed — continue without cover

        # Save full-size cover to filesystem (not in DB)
        _cover_blob_for_file = cover_blob  # keep ref for filesystem write after INSERT

        # Handle series (many-to-many)
        series_names = request.form.getlist("series_name[]")
        series_indexes = request.form.getlist("series_index[]")

        # Handle edition linking
        link_work_id = request.form.get("work_id", "").strip()
        is_primary = 1
        if link_work_id:
            is_primary = 0  # new edition is secondary
            # Ensure the parent book has a work_id; if not, assign one (use parent's own id)
            parent = db.execute("SELECT * FROM books WHERE id = ?", (link_work_id,)).fetchone()
            if parent and not parent["work_id"]:
                db.execute("UPDATE books SET work_id = ?, is_primary_edition = 1 WHERE id = ?",
                           (link_work_id, link_work_id))
            elif parent and parent["work_id"]:
                # Parent already has a work_id; use that instead
                link_work_id = parent["work_id"]
            if parent:
                inherited_taxonomy = _apply_work_taxonomy(db, parent)
                for field in TAXONOMY_FIELD_NAMES:
                    info[field] = _normalize_taxonomy_values(inherited_taxonomy.get(field))

        db.execute("""
            INSERT INTO books
            (id, name, subtitle, author, slug, language, original_title, original_language,
             original_publication_date, publication_date, isbn, pages, starting_page,
             publisher, tags, summary, translator, illustrator, editor,
             foreword_author, epilogue_author, contributing_author,
             status, source_type, source_id, purchase_date, purchase_price,
             borrowed_start, borrowed_end, is_gift, has_cover, cover_color, cover_palette, cover_hash,
             cover_thumb, library_id, work_id, is_primary_edition,
             format, binding, audio_format, total_time_seconds)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            book_id, info["name"], info["subtitle"], info["author"], _slugify(info["name"]),
            info["language"], info["original_title"],
            info["original_language"], info["original_publication_date"],
            info["publication_date"], info["isbn"],
            info["pages"], info["starting_page"],
            info["publisher"], info.get("tags", ""), info["summary"],
            info["translator"], info["illustrator"],
            info["editor"], info["foreword_author"], info["epilogue_author"],
            info["contributing_author"], info["status"],
            info["source_type"], info["source_id"],
            info["purchase_date"], info["purchase_price"],
            info["borrowed_start"], info["borrowed_end"],
            info["is_gift"],
            has_cover, cover_color, cover_palette_json, cover_hash,
            cover_thumb, active_lib, link_work_id or None, is_primary,
            info["format"], info["binding"], info["audio_format"],
            info["total_time_seconds"],
        ))
        if link_work_id:
            _set_work_taxonomy(
                db,
                link_work_id,
                {field: info[field] for field in TAXONOMY_FIELD_NAMES},
            )
        else:
            db.execute("""
                UPDATE books
                SET genres=?, subgenres=?, forms=?, themes=?, settings=?, historical_periods=?, subjects=?, audiences=?
                WHERE id=?
            """, (
                info["genres"], info["subgenres"], info["forms"], info["themes"], info["settings"],
                info["historical_periods"], info["subjects"], info["audiences"],
                book_id,
            ))

        # Save the full-size cover image to the local filesystem
        if _cover_blob_for_file:
            _save_image_file(_cover_path(book_id), _cover_blob_for_file)

        # Insert book_series entries
        for s_name, s_idx in zip(series_names, series_indexes):
            s_name = s_name.strip()
            s_idx = s_idx.strip()
            if not s_name:
                continue
            existing = db.execute(
                f"SELECT id FROM series WHERE name = ? AND {lf}",
                (s_name,) + lp
            ).fetchone()
            if existing:
                sid = existing["id"]
            else:
                db.execute("INSERT INTO series (name, library_id) VALUES (?, ?)",
                           (s_name, active_lib))
                db.commit()
                sid = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            db.execute(
                "INSERT OR IGNORE INTO book_series (book_id, series_id, series_index) VALUES (?, ?, ?)",
                (book_id, sid, s_idx)
            )
        db.commit()

        # Create initial reading for the new book
        db.execute(
            "INSERT INTO readings (book_id, reading_number, status) VALUES (?, 1, ?)",
            (book_id, info["status"]),
        )
        db.commit()

        flash(f"Book '{name}' added.", "success")
        return redirect(url_for("book_detail", book_id=book_id))

    sources = db.execute("SELECT * FROM sources ORDER BY name").fetchall()
    sources = [dict(s) for s in sources]
    purchase_sources = [s for s in sources if s["type"] in PURCHASE_SOURCE_TYPES]
    borrow_sources = [s for s in sources if s["type"] in BORROW_SOURCE_TYPES]
    gift_sources = [s for s in sources if s["type"] in GIFT_SOURCE_TYPES]
    languages = _collect_languages()
    suggestions = _collect_field_values(
        "author", *TAXONOMY_FIELD_NAMES, "publisher",
        "translator", "illustrator", "editor", "foreword_author",
        "epilogue_author", "contributing_author",
    )
    all_series = [dict(r) for r in db.execute(
        f"SELECT id, name FROM series WHERE {lf} ORDER BY name COLLATE NOCASE", lp
    ).fetchall()]

    # Pre-fill for "new edition" flow
    prefill = {}
    parent_work_id = request.args.get("work_id", "").strip()
    parent_book_name = ""
    if parent_work_id:
        primary = _get_primary_edition(db, parent_work_id)
        if not primary:
            # The parent book may not have a work_id yet; look up by book id
            primary = db.execute("SELECT * FROM books WHERE id = ?", (parent_work_id,)).fetchone()
            if primary:
                primary = dict(primary)
        if primary:
            primary = _apply_work_taxonomy(db, primary)
            parent_book_name = primary.get("name", "")
            for f in ("author", "original_title", "original_language",
                      "original_publication_date", *TAXONOMY_FIELD_NAMES, "summary",
                      "translator", "illustrator", "editor", "foreword_author",
                      "epilogue_author", "contributing_author"):
                prefill[f] = primary.get(f, "")

    # Pre-fill from ISBN lookup (query params)
    for key in ("name", "subtitle", "author", "publisher", "isbn",
                "publication_date", *TAXONOMY_FIELD_NAMES, "pages", "cover_url"):
        val = request.args.get(key, "").strip()
        if val and key not in prefill:
            prefill[key] = val

    return render_template("new_book.html",
                           purchase_sources=purchase_sources, borrow_sources=borrow_sources,
                           gift_sources=gift_sources,
                           languages=languages, suggestions=suggestions,
                           all_series=all_series,
                           prefill=prefill,
                           parent_work_id=parent_work_id,
                           parent_book_name=parent_book_name,
                           taxonomy_fields=TAXONOMY_FIELDS,
                           default_library_id=lib_ids[0] if lib_ids else 1)


# ═══════════════════════════════════════════════════════════════════════════
# Routes – Sources
# ═══════════════════════════════════════════════════════════════════════════

@app.route("/sources")
def sources_list():
    """Sources management page."""
    db = get_db()
    sources = [dict(r) for r in db.execute("SELECT * FROM sources ORDER BY name").fetchall()]
    source_sections, source_map_points, source_map_missing_count = _prepare_source_directory_rows(sources)
    return render_template(
        "sources.html",
        sources=sources,
        source_types=SOURCE_TYPES,
        place_source_types=sorted(PLACE_SOURCE_TYPES),
        event_source_types=sorted(EVENT_SOURCE_TYPES),
        closable_source_types=sorted(CLOSABLE_SOURCE_TYPES),
        source_sections=source_sections,
        source_map_points=source_map_points,
        source_map_missing_count=source_map_missing_count,
    )


@app.route("/sources/add", methods=["POST"])
def add_source():
    db = get_db()
    source_type = request.form.get("source_type", "").strip()
    payload, error = _clean_source_place_fields(request.form, source_type)
    if error:
        flash(error, "error")
        return redirect(url_for("sources_list"))

    db.execute(
        "INSERT INTO sources (id, type, name, location, address, latitude, longitude, start_date, end_date, is_permanently_closed, url, notes) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            str(uuid_module.uuid4()),
            payload["source_type"],
            payload["name"],
            payload["location"],
            payload["address"],
            payload["latitude"],
            payload["longitude"],
            payload["start_date"],
            payload["end_date"],
            payload["is_permanently_closed"],
            payload["url"],
            payload["notes"],
        ),
    )
    db.commit()
    flash(f"Source '{payload['name']}' added.", "success")
    return redirect(url_for("sources_list"))


@app.route("/sources/<source_id>/edit", methods=["POST"])
def edit_source(source_id: str):
    db = get_db()
    row = db.execute("SELECT id FROM sources WHERE id = ?", (source_id,)).fetchone()
    if not row:
        abort(404)

    source_type = request.form.get("source_type", "").strip()
    payload, error = _clean_source_place_fields(request.form, source_type)
    if error:
        flash(error, "error")
        return redirect(url_for("sources_list"))

    db.execute("""
        UPDATE sources
        SET type=?, name=?, location=?, address=?, latitude=?, longitude=?,
            start_date=?, end_date=?, is_permanently_closed=?, url=?, notes=?
        WHERE id=?
    """, (
        payload["source_type"],
        payload["name"],
        payload["location"],
        payload["address"],
        payload["latitude"],
        payload["longitude"],
        payload["start_date"],
        payload["end_date"],
        payload["is_permanently_closed"],
        payload["url"],
        payload["notes"],
        source_id,
    ))
    db.commit()
    flash("Source updated.", "success")
    return redirect(url_for("sources_list"))


@app.route("/sources/<source_id>/delete", methods=["POST"])
def delete_source(source_id: str):
    db = get_db()
    db.execute("DELETE FROM sources WHERE id = ?", (source_id,))
    db.commit()
    flash("Source deleted.", "success")
    return redirect(url_for("sources_list"))


# ═══════════════════════════════════════════════════════════════════════════
# Routes – Library management
# ═══════════════════════════════════════════════════════════════════════════

@app.route("/library/switch", methods=["POST"])
def switch_library():
    """Update selected libraries (comma-separated IDs in cookie)."""
    raw = request.form.get("library_ids", "")
    db = get_db()
    all_ids = {r["id"] for r in db.execute("SELECT id FROM libraries").fetchall()}
    selected: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        try:
            lid = int(part)
            if lid in all_ids:
                selected.append(lid)
        except (ValueError, TypeError):
            pass
    # Empty string = all libraries selected
    cookie_val = ",".join(str(i) for i in selected) if len(selected) < len(all_ids) else ""
    resp = make_response(redirect(request.referrer or url_for("index")))
    resp.set_cookie("librarium_library", cookie_val, max_age=60 * 60 * 24 * 365 * 5,
                     samesite="Lax", httponly=True)
    return resp


@app.route("/settings/similar-works", methods=["POST"])
def update_similar_works_settings():
    """Persist the taxonomy fields used by Similar Works comparisons."""
    selected = set(request.form.getlist("similar_fields"))
    cookie_val = ",".join(field for field in TAXONOMY_FIELD_NAMES if field in selected)
    resp = make_response(redirect(request.referrer or url_for("index")))
    resp.set_cookie("librarium_similar_fields", cookie_val, max_age=60 * 60 * 24 * 365 * 5,
                    samesite="Lax", httponly=True)
    return resp


# ── Manual backup ────────────────────────────────────────────────────────

@app.route("/backup/create", methods=["POST"])
def create_backup():
    """Manually create a database and image snapshot."""
    name = backup_database(skip_if_recent=False)
    if name:
        flash(f"Backup created: {name}", "success")
    else:
        flash("Backup failed — database not found.", "error")
    return redirect(request.referrer or url_for("index"))


@app.route("/api/shutdown-backup", methods=["POST"])
def shutdown_backup():
    """Create a local backup before the Electron shell quits."""
    try:
        name = backup_database(skip_if_recent=False)
    except Exception as e:
        print(f"[backup] Local shutdown backup failed: {e}")
        return jsonify({"ok": False, "backup": None, "error": f"Local backup failed: {e}"}), 500

    return jsonify({"ok": True, "backup": name})


@app.route("/library/create", methods=["POST"])
def create_library():
    """Create a new library."""
    name = request.form.get("name", "").strip()
    if not name:
        flash("Library name is required.", "error")
        return redirect(request.referrer or url_for("index"))
    slug = _slugify(name)
    db = get_db()
    existing = db.execute("SELECT id FROM libraries WHERE slug = ?", (slug,)).fetchone()
    if existing:
        flash("A library with that name already exists.", "error")
        return redirect(request.referrer or url_for("index"))
    db.execute("INSERT INTO libraries (name, slug) VALUES (?, ?)", (name, slug))
    db.commit()
    new_lib = db.execute("SELECT id FROM libraries WHERE slug = ?", (slug,)).fetchone()
    resp = make_response(redirect(request.referrer or url_for("index")))
    resp.set_cookie("librarium_library", str(new_lib["id"]), max_age=60 * 60 * 24 * 365 * 5,
                     samesite="Lax", httponly=True)
    flash(f"Library '{name}' created.", "success")
    return resp


@app.route("/library/<int:lib_id>/rename", methods=["POST"])
def rename_library(lib_id: int):
    """Rename a library."""
    db = get_db()
    row = db.execute("SELECT id FROM libraries WHERE id = ?", (lib_id,)).fetchone()
    if not row:
        abort(404)
    name = request.form.get("name", "").strip()
    if not name:
        flash("Library name is required.", "error")
        return redirect(request.referrer or url_for("index"))
    slug = _slugify(name)
    conflict = db.execute("SELECT id FROM libraries WHERE slug = ? AND id != ?", (slug, lib_id)).fetchone()
    if conflict:
        flash("A library with that name already exists.", "error")
        return redirect(request.referrer or url_for("index"))
    db.execute("UPDATE libraries SET name = ?, slug = ? WHERE id = ?", (name, slug, lib_id))
    db.commit()
    flash(f"Library renamed to '{name}'.", "success")
    return redirect(request.referrer or url_for("index"))


@app.route("/library/<int:lib_id>/delete", methods=["POST"])
def delete_library(lib_id: int):
    """Delete a library and all its data."""
    db = get_db()
    row = db.execute("SELECT id, name FROM libraries WHERE id = ?", (lib_id,)).fetchone()
    if not row:
        abort(404)
    # Prevent deleting the last library
    count = db.execute("SELECT COUNT(*) AS c FROM libraries").fetchone()["c"]
    if count <= 1:
        flash("Cannot delete the only library.", "error")
        return redirect(request.referrer or url_for("index"))
    lib_name = row["name"]
    # Delete all data belonging to this library
    book_ids = [r["id"] for r in db.execute("SELECT id FROM books WHERE library_id = ?", (lib_id,)).fetchall()]
    work_ids = [
        r["work_id"]
        for r in db.execute(
            "SELECT DISTINCT work_id FROM books WHERE library_id = ? AND work_id IS NOT NULL",
            (lib_id,),
        ).fetchall()
    ]
    work_taxonomy = {}
    for work_id in work_ids:
        _merge_work_taxonomy(db, work_id)
        work_taxonomy[work_id] = _get_work_taxonomy(db, work_id) or {
            field: "" for field in TAXONOMY_FIELD_NAMES
        }
    for bid in book_ids:
        db.execute("DELETE FROM sessions WHERE book_id = ?", (bid,))
        db.execute("DELETE FROM periods WHERE book_id = ?", (bid,))
        db.execute("DELETE FROM ratings WHERE book_id = ?", (bid,))
        db.execute("DELETE FROM readings WHERE book_id = ?", (bid,))
    db.execute("DELETE FROM books WHERE library_id = ?", (lib_id,))
    for work_id in work_ids:
        remaining = db.execute(
            "SELECT id, is_primary_edition FROM books WHERE work_id = ? "
            "ORDER BY is_primary_edition DESC, name COLLATE NOCASE",
            (work_id,),
        ).fetchall()
        if not remaining:
            db.execute("DELETE FROM work_taxonomy WHERE work_id = ?", (work_id,))
        elif len(remaining) == 1:
            remaining_id = remaining[0]["id"]
            db.execute(
                "UPDATE books SET work_id = NULL, is_primary_edition = 1 WHERE id = ?",
                (remaining_id,),
            )
            _set_book_taxonomy(db, remaining_id, work_taxonomy[work_id])
            db.execute("DELETE FROM work_taxonomy WHERE work_id = ?", (work_id,))
        elif not any(row["is_primary_edition"] for row in remaining):
            db.execute("UPDATE books SET is_primary_edition = 1 WHERE id = ?", (remaining[0]["id"],))
    db.execute("DELETE FROM libraries WHERE id = ?", (lib_id,))
    db.commit()
    # Remove the deleted library from the selection cookie
    current = request.cookies.get("librarium_library", "")
    remaining_ids = [p.strip() for p in current.split(",") if p.strip() and p.strip() != str(lib_id)]
    new_cookie = ",".join(remaining_ids)
    if new_cookie != current:
        resp = make_response(redirect(request.referrer or url_for("index")))
        resp.set_cookie("librarium_library", new_cookie, max_age=60 * 60 * 24 * 365 * 5,
                         samesite="Lax", httponly=True)
        flash(f"Library '{lib_name}' deleted.", "success")
        return resp
    flash(f"Library '{lib_name}' deleted.", "success")
    return redirect(request.referrer or url_for("index"))


# ═══════════════════════════════════════════════════════════════════════════
# Routes – User management
# ═══════════════════════════════════════════════════════════════════════════

# Module-level state shared between the main Flask server and the
# ═══════════════════════════════════════════════════════════════════════════
# Routes – User management
# ═══════════════════════════════════════════════════════════════════════════

@app.route("/users")
def user_select():
    """Show user selection / creation page."""
    users_data = _load_users()
    legacy_exists = (DATA_DIR / "librarium.db").exists() and not users_data["users"]
    return render_template("users.html", users=users_data["users"],
                           legacy_exists=legacy_exists)


@app.route("/users/create", methods=["POST"])
def user_create():
    """Create a new user profile."""
    name = request.form.get("name", "").strip()
    if not name:
        flash("Please enter a name.", "error")
        return redirect(url_for("user_select"))

    slug = _sanitize_username(name)
    if not slug:
        flash("Name must contain at least one letter or number.", "error")
        return redirect(url_for("user_select"))

    users_data = _load_users()
    # Check for duplicate
    for u in users_data["users"]:
        if _sanitize_username(u["name"]) == slug:
            flash(f"A user with a similar name already exists.", "error")
            return redirect(url_for("user_select"))

    # Handle import of existing DB
    import_file = request.files.get("import_db")
    db_path = _get_user_db_path(name)

    if import_file and import_file.filename:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        import_file.save(str(db_path))
    elif request.form.get("import_legacy") == "1":
        legacy = DATA_DIR / "librarium.db"
        if legacy.exists():
            shutil.copy2(str(legacy), str(db_path))

    users_data["users"].append({"name": name, "db_file": f"{slug}.db", "backup_dir": ""})
    users_data["last_user"] = name
    _save_users(users_data)

    # Set the user cookie and run migrations for their DB
    _set_active_user_db(name)
    _run_all_migrations()

    resp = make_response(redirect(url_for("index")))
    resp.set_cookie("librarium_user", name, max_age=60 * 60 * 24 * 365 * 5,
                     samesite="Lax")
    return resp


@app.route("/users/switch", methods=["POST"])
def user_switch():
    """Switch to a different user."""
    name = request.form.get("name", "").strip()
    users_data = _load_users()

    found = False
    for u in users_data["users"]:
        if u["name"] == name:
            found = True
            break

    if not found:
        flash("User not found.", "error")
        return redirect(url_for("user_select"))

    users_data["last_user"] = name
    _save_users(users_data)
    _set_active_user_db(name)
    _run_all_migrations()

    resp = make_response(redirect(url_for("index")))
    resp.set_cookie("librarium_user", name, max_age=60 * 60 * 24 * 365 * 5,
                     samesite="Lax")
    return resp


@app.route("/users/update-backup-dir", methods=["POST"])
def user_update_backup_dir():
    """Update the backup directory for the current user."""
    current_user = _get_valid_current_user()
    if not current_user:
        abort(400)
    new_dir = request.form.get("backup_dir", "").strip()
    users_data = _load_users()
    for u in users_data["users"]:
        if u["name"] == current_user:
            u["backup_dir"] = new_dir
            break
    _save_users(users_data)
    global BACKUP_DIR
    BACKUP_DIR = _get_user_backup_dir(current_user)
    flash("Backup directory updated.", "success")
    return redirect(request.referrer or url_for("index"))


def _navigation_request_url() -> str:
    if request.endpoint == "series_list":
        return request.path
    query_string = request.query_string.decode("utf-8", errors="replace")
    return request.path + (f"?{query_string}" if query_string else "")


def _is_internal_navigation_url(target_url: str) -> bool:
    parsed_url = urllib.parse.urlsplit(target_url)
    return (
        target_url.startswith("/")
        and not target_url.startswith("//")
        and not parsed_url.scheme
        and not parsed_url.netloc
    )


def _navigation_history_from_session() -> list[dict[str, str]]:
    raw_history = session.get(NAVIGATION_HISTORY_KEY, [])
    if not isinstance(raw_history, list):
        return []

    history = []
    for item in raw_history:
        if not isinstance(item, dict):
            continue
        target_url = item.get("url")
        label = item.get("label")
        if (
            not isinstance(target_url, str)
            or not _is_internal_navigation_url(target_url)
            or not isinstance(label, str)
            or not label.strip()
        ):
            continue
        entry = {"url": target_url, "label": label[:200]}
        label_key = item.get("label_key")
        if isinstance(label_key, str) and len(label_key) <= 80:
            entry["label_key"] = label_key
        history.append(entry)
    return history[-NAVIGATION_HISTORY_LIMIT:]


def _navigation_book_name(book_id: str | None) -> str:
    if not book_id:
        return "Book"
    try:
        row = get_db().execute("SELECT name FROM books WHERE id = ?", (book_id,)).fetchone()
    except sqlite3.Error:
        row = None
    return (row["name"] or "Book") if row else "Book"


def _navigation_page_label() -> dict[str, str]:
    endpoint = request.endpoint or ""
    static_labels = {
        "dashboard": {"label": "Dashboard", "label_key": "nav.dashboard"},
        "index": {"label": "Library", "label_key": "nav.library"},
        "taxonomy_index": {"label": "Index", "label_key": "nav.index"},
        "global_stats": {"label": "Stats", "label_key": "nav.stats"},
        "calendar_view": {"label": "Calendar", "label_key": "nav.calendar"},
        "activity": {"label": "Activity", "label_key": "nav.activity"},
        "authors_list": {"label": "Authors", "label_key": "nav.authors"},
        "series_list": {"label": "Series", "label_key": "nav.series"},
        "sources_list": {"label": "Sources", "label_key": "nav.sources"},
        "new_book": {"label": "Add Book", "label_key": "addBook.title"},
        "edit_metadata": {"label": "Edit Metadata", "label_key": "bookForm.editMetadata"},
        "edit_author": {"label": "Edit Author Details", "label_key": "editAuthor.title"},
    }
    if endpoint in static_labels:
        return dict(static_labels[endpoint])

    view_args = request.view_args or {}
    if endpoint == "book_detail":
        return {"label": _navigation_book_name(view_args.get("book_id"))}
    if endpoint == "author_detail":
        return {"label": view_args.get("author_name") or "Author"}
    if endpoint == "series_detail":
        try:
            row = get_db().execute(
                "SELECT name FROM series WHERE id = ?", (view_args.get("series_id"),)
            ).fetchone()
        except sqlite3.Error:
            row = None
        return {"label": (row["name"] or "Series") if row else "Series"}

    year_labels = {
        "stats_year": "Reading Statistics for",
        "stats_year_time": "Time Read in",
        "stats_year_authors": "Authors Read in",
        "stats_year_books": "Books Finished in",
        "stats_year_bought": "Books Bought in",
    }
    if endpoint in year_labels:
        year = str(view_args.get("year") or "").strip()
        return {"label": f"{year_labels[endpoint]} {year}".strip()}

    fallback_label = endpoint.replace("_", " ").strip().title() or "Librarium"
    return {"label": fallback_label}


def _navigation_fallback() -> dict[str, str] | None:
    endpoint = request.endpoint or ""
    view_args = request.view_args or {}
    if endpoint == "book_detail":
        return {"url": url_for("index"), "label": "Library", "label_key": "nav.library"}
    if endpoint == "author_detail":
        return {"url": url_for("authors_list"), "label": "Authors", "label_key": "nav.authors"}
    if endpoint == "edit_author":
        author_name = view_args.get("author_name") or "Author"
        return {
            "url": url_for("author_detail", author_name=author_name),
            "label": author_name,
        }
    if endpoint == "series_detail":
        return {"url": url_for("series_list"), "label": "Series", "label_key": "nav.series"}
    if endpoint == "edit_metadata":
        book_id = view_args.get("book_id")
        return {
            "url": url_for("book_detail", book_id=book_id),
            "label": _navigation_book_name(book_id),
        }
    if endpoint == "new_book":
        return {"url": url_for("index"), "label": "Library", "label_key": "nav.library"}
    if endpoint in {
        "stats_year",
        "stats_year_time",
        "stats_year_authors",
        "stats_year_books",
        "stats_year_bought",
    }:
        return {"url": url_for("global_stats"), "label": "Stats", "label_key": "nav.stats"}
    return None


def _should_track_navigation() -> bool:
    if request.method != "GET" or not request.endpoint:
        return False
    if request.path == "/navigation/back":
        return False
    excluded_prefixes = (
        "/api/",
        "/static/",
        "/cover/",
        "/author_photo",
        "/character_portrait",
        "/auth/",
        "/users",
    )
    return not request.path.startswith(excluded_prefixes)


@app.route("/navigation/back")
def navigation_back():
    """Return to the previous page in the current session's page history."""
    history = _navigation_history_from_session()
    if len(history) < 2:
        session.pop(NAVIGATION_HISTORY_KEY, None)
        return redirect(url_for("dashboard"))

    target = history[-2]
    session[NAVIGATION_HISTORY_KEY] = history[:-2]
    return redirect(target["url"])


@app.before_request
def check_user_selected():
    """Redirect to user selection if no local user is set."""
    exempt = ("/static", "/api/shutdown-backup")
    if any(request.path.startswith(p) for p in exempt):
        return
    # Then check user selection
    exempt_user = ("/users",)
    if any(request.path.startswith(p) for p in exempt_user):
        return
    users_data = _load_users()
    if not users_data["users"]:
        return redirect(url_for("user_select"))
    current_user = _get_valid_current_user()
    if not current_user:
        default_user = _get_default_user(users_data)
        if default_user:
            _set_active_user_db(default_user)
            g._pending_user_cookie = default_user
        else:
            return redirect(url_for("user_select"))


@app.after_request
def set_pending_user_cookie(response):
    """Set user cookie if auto-selected."""
    pending = getattr(g, "_pending_user_cookie", None)
    if pending:
        response.set_cookie("librarium_user", pending, max_age=60 * 60 * 24 * 365 * 5,
                             samesite="Lax")
    return response


@app.before_request
def prepare_navigation_history():
    """Prepare the previous page for the shared back button."""
    if not _should_track_navigation():
        return

    current_url = _navigation_request_url()
    history = _navigation_history_from_session()
    if history and history[-1]["url"] == current_url:
        history.pop()

    g._navigation_track = True
    g._navigation_current_url = current_url
    g._navigation_history = history
    g._navigation_back = history[-1] if history else None


@app.after_request
def record_navigation_history(response):
    """Record successful HTML pages while keeping the session history bounded."""
    if (
        not getattr(g, "_navigation_track", False)
        or response.status_code != 200
        or response.mimetype != "text/html"
    ):
        return response

    history = list(getattr(g, "_navigation_history", []))
    current_url = g._navigation_current_url
    if history and history[-1]["url"] == current_url:
        history.pop()
    history.append({"url": current_url, **_navigation_page_label()})
    session[NAVIGATION_HISTORY_KEY] = history[-NAVIGATION_HISTORY_LIMIT:]
    return response


# ═══════════════════════════════════════════════════════════════════════════
# Routes – Re-read
# ═══════════════════════════════════════════════════════════════════════════

@app.route("/book/<book_id>/reread", methods=["POST"])
def start_reread(book_id: str):
    """Start a new reading of a book."""
    db = get_db()
    book = db.execute("SELECT id, status FROM books WHERE id = ?", (book_id,)).fetchone()
    if not book:
        abort(404)

    # Get the highest reading_number for this book
    row = db.execute(
        "SELECT MAX(reading_number) AS n FROM readings WHERE book_id = ?", (book_id,)
    ).fetchone()
    next_number = (row["n"] or 0) + 1

    # Mark any current 'reading' readings as 'abandoned' (safety)
    db.execute(
        "UPDATE readings SET status = 'finished' "
        "WHERE book_id = ? AND status = 'reading'",
        (book_id,),
    )

    # Create the new reading
    db.execute(
        "INSERT INTO readings (book_id, reading_number, status) VALUES (?, ?, 'reading')",
        (book_id, next_number),
    )

    # Update book status to 'reading'
    db.execute("UPDATE books SET status = 'reading' WHERE id = ?", (book_id,))
    db.commit()

    flash(f"Re-read #{next_number} started!", "success")
    return redirect(url_for("book_detail", book_id=book_id))


@app.route("/book/<book_id>/reading/<int:reading_id>/delete", methods=["POST"])
def delete_reading(book_id: str, reading_id: int):
    """Delete a single reading and its sessions/periods, then renumber."""
    db = get_db()
    book = db.execute("SELECT id FROM books WHERE id = ?", (book_id,)).fetchone()
    if not book:
        abort(404)

    reading = db.execute(
        "SELECT id, reading_number FROM readings WHERE id = ? AND book_id = ?",
        (reading_id, book_id),
    ).fetchone()
    if not reading:
        abort(404)

    # Prevent deleting the only reading
    count = db.execute(
        "SELECT COUNT(*) AS c FROM readings WHERE book_id = ?", (book_id,)
    ).fetchone()["c"]
    if count <= 1:
        flash("Cannot delete the only reading of a book.", "error")
        return redirect(url_for("book_detail", book_id=book_id))

    # Delete sessions and periods linked to this reading
    db.execute("DELETE FROM sessions WHERE reading_id = ?", (reading_id,))
    db.execute("DELETE FROM periods WHERE reading_id = ?", (reading_id,))
    db.execute("DELETE FROM readings WHERE id = ?", (reading_id,))

    # Renumber the remaining readings sequentially
    remaining = db.execute(
        "SELECT id FROM readings WHERE book_id = ? ORDER BY reading_number",
        (book_id,),
    ).fetchall()
    for idx, row in enumerate(remaining, start=1):
        db.execute(
            "UPDATE readings SET reading_number = ? WHERE id = ?",
            (idx, row["id"]),
        )

    # Update book status to match the latest remaining reading
    latest = db.execute(
        "SELECT status FROM readings WHERE book_id = ? ORDER BY reading_number DESC LIMIT 1",
        (book_id,),
    ).fetchone()
    if latest:
        db.execute(
            "UPDATE books SET status = ? WHERE id = ?",
            (latest["status"], book_id),
        )

    db.commit()
    flash(f"Reading #{reading['reading_number']} deleted.", "success")
    return redirect(url_for("book_detail", book_id=book_id))


# ═══════════════════════════════════════════════════════════════════════════
# Routes – Delete book
# ═══════════════════════════════════════════════════════════════════════════

@app.route("/book/<book_id>/delete", methods=["POST"])
def delete_book(book_id: str):
    db = get_db()
    # Fetch complete book data before deletion
    book = db.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
    if not book:
        abort(404)

    work_id = book["work_id"]
    if work_id:
        _merge_work_taxonomy(db, work_id)
        book = db.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
    book_dict = _apply_work_taxonomy(db, book)
    work_members = []
    if work_id:
        work_members = [
            dict(row)
            for row in db.execute(
                "SELECT id, is_primary_edition FROM books WHERE work_id = ? AND id != ?",
                (work_id, book_id),
            ).fetchall()
        ]
    # Fetch all related data
    readings = db.execute("SELECT * FROM readings WHERE book_id = ?", (book_id,)).fetchall()
    readings_data = [dict(r) for r in readings]
    sessions = db.execute("SELECT * FROM sessions WHERE book_id = ?", (book_id,)).fetchall()
    sessions_data = [dict(s) for s in sessions]
    periods = db.execute("SELECT * FROM periods WHERE book_id = ?", (book_id,)).fetchall()
    periods_data = [dict(p) for p in periods]
    chapters = db.execute("SELECT * FROM chapters WHERE book_id = ?", (book_id,)).fetchall()
    chapters_data = [dict(chapter) for chapter in chapters]
    characters_data = [
        dict(character)
        for character in db.execute(
            "SELECT * FROM characters WHERE book_id = ?",
            (book_id,),
        ).fetchall()
    ]
    for character in characters_data:
        if _character_portrait_path(character["id"]).is_file():
            character["portrait_thumb"] = None
    character_portraits_data = [
        dict(portrait)
        for portrait in db.execute(
            "SELECT p.* FROM character_portraits p "
            "JOIN characters c ON c.id = p.character_id WHERE c.book_id = ?",
            (book_id,),
        ).fetchall()
    ]
    for portrait in character_portraits_data:
        if _character_portrait_path(portrait["id"]).is_file():
            portrait["portrait_thumb"] = None
    ratings = db.execute("SELECT * FROM ratings WHERE book_id = ?", (book_id,)).fetchall()
    ratings_data = [dict(r) for r in ratings]
    
    # Store backup in session (BLOB fields need special handling)
    backup = {
        "book": book_dict,
        "readings": readings_data,
        "sessions": sessions_data,
        "periods": periods_data,
        "chapters": chapters_data,
        "characters": characters_data,
        "character_portraits": character_portraits_data,
        "ratings": ratings_data,
        "work_taxonomy": _get_work_taxonomy(db, work_id) if work_id else None,
        "work_members": work_members,
    }
    session["deleted_book_backup"] = backup
    session.modified = True

    # Edition handling: keep shared classification with the remaining work.
    wid = book_dict.get("work_id")
    if wid:
        _merge_work_taxonomy(db, wid)
        shared_taxonomy = _get_work_taxonomy(db, wid) or {
            field: "" for field in TAXONOMY_FIELD_NAMES
        }
        remaining_books = db.execute(
            "SELECT id FROM books WHERE work_id = ? AND id != ? ORDER BY is_primary_edition DESC, name COLLATE NOCASE",
            (wid, book_id),
        ).fetchall()
        if len(remaining_books) == 1:
            remaining_id = remaining_books[0]["id"]
            db.execute(
                "UPDATE books SET work_id = NULL, is_primary_edition = 1 WHERE id = ?",
                (remaining_id,),
            )
            _set_book_taxonomy(db, remaining_id, shared_taxonomy)
            db.execute("DELETE FROM work_taxonomy WHERE work_id = ?", (wid,))
        elif len(remaining_books) > 1 and book_dict.get("is_primary_edition"):
            db.execute("UPDATE books SET is_primary_edition = 1 WHERE id = ?", (remaining_books[0]["id"],))
        elif not remaining_books:
            db.execute("DELETE FROM work_taxonomy WHERE work_id = ?", (wid,))
    
    # Delete from DB
    db.execute("DELETE FROM readings WHERE book_id = ?", (book_id,))
    db.execute("DELETE FROM books WHERE id = ?", (book_id,))
    db.commit()
    # Keep portrait files in place so the undo flow can restore them by ID.
    
    book_name = book_dict.get("name", "Book")
    flash(f"Book '{book_name}' deleted. <a href='#' onclick='undoDelete(event)' class='undo-link'>Undo</a>", "success")
    return redirect(url_for("index"))


@app.route("/book/undo-delete", methods=["POST"])
def undo_delete_book():
    """Restore the most recently deleted book from session backup."""
    if "deleted_book_backup" not in session:
        flash("Nothing to undo.", "warning")
        return redirect(url_for("index"))
    
    backup = session.pop("deleted_book_backup")
    session.modified = True
    db = get_db()
    
    try:
        book = backup["book"]
        def restore_rows(table: str, rows: list[dict]) -> None:
            if not rows:
                return
            table_columns = [
                row["name"]
                for row in db.execute(f"PRAGMA table_info({table})").fetchall()
            ]
            columns = [column for column in table_columns if column in rows[0]]
            column_sql = ", ".join(columns)
            placeholders = ", ".join("?" for _ in columns)
            for row in rows:
                db.execute(
                    f"INSERT INTO {table} ({column_sql}) VALUES ({placeholders})",
                    [row.get(column) for column in columns],
                )

        book_columns = [
            row["name"]
            for row in db.execute("PRAGMA table_info(books)").fetchall()
            if row["name"] in book
        ]
        columns = ", ".join(book_columns)
        placeholders = ", ".join("?" for _ in book_columns)
        db.execute(
            f"INSERT INTO books ({columns}) VALUES ({placeholders})",
            [book.get(column) for column in book_columns],
        )

        work_id = book.get("work_id")
        if work_id:
            for member in backup.get("work_members", []):
                db.execute(
                    "UPDATE books SET work_id = ?, is_primary_edition = ? WHERE id = ?",
                    (work_id, member.get("is_primary_edition", 0), member.get("id")),
                )
            db.execute(
                "UPDATE books SET work_id = ?, is_primary_edition = ? WHERE id = ?",
                (work_id, book.get("is_primary_edition", 1), book.get("id")),
            )
            taxonomy = backup.get("work_taxonomy") or {
                field: book.get(field, "") for field in TAXONOMY_FIELD_NAMES
            }
            _set_work_taxonomy(db, work_id, taxonomy)

        restore_rows("readings", backup["readings"])
        restore_rows("sessions", backup["sessions"])
        restore_rows("periods", backup["periods"])
        restore_rows("chapters", backup.get("chapters", []))
        restore_rows("characters", backup.get("characters", []))
        restore_rows("character_portraits", backup.get("character_portraits", []))
        restore_rows("ratings", backup["ratings"])

        for portrait in backup.get("character_portraits", []):
            portrait_path = _character_portrait_path(portrait["id"])
            if portrait_path.is_file() and portrait.get("portrait_thumb") is None:
                portrait_thumb = _generate_thumbnail(portrait_path.read_bytes())
                if not portrait_thumb:
                    raise ValueError(f"Could not restore thumbnail for character portrait {portrait['id']}.")
                db.execute(
                    "UPDATE character_portraits SET portrait_thumb = ? WHERE id = ?",
                    (portrait_thumb, portrait["id"]),
                )
        for character in backup.get("characters", []):
            primary_portrait = _primary_character_portrait(db, int(character["id"]))
            _sync_character_primary_portrait(
                db,
                int(character["id"]),
                int(primary_portrait["id"]) if primary_portrait else None,
            )
        
        db.commit()
        book_name = backup["book"].get("name", "Book")
        flash(f"Book '{book_name}' restored.", "success")
    except Exception as e:
        db.rollback()
        flash(f"Error restoring book: {str(e)}", "error")
    
    book_id = backup["book"].get("id")
    return redirect(url_for("book_detail", book_id=book_id) if book_id else url_for("index"))


# ═══════════════════════════════════════════════════════════════════════════
# Main
# ═══════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    # ── Migrate legacy data/ folder to AppData ──────────────────────────
    _legacy_data = APP_DIR / "data"
    if _legacy_data.is_dir() and _legacy_data != DATA_DIR:
        _legacy_users = _legacy_data / "users.json"
        if _legacy_users.exists() and not USERS_FILE.exists():
            shutil.copy2(str(_legacy_users), str(USERS_FILE))
            print(f"[migrate] Copied users.json → {USERS_FILE}")
        for _dbf in _legacy_data.glob("*.db"):
            _dest = DATA_DIR / _dbf.name
            if not _dest.exists():
                shutil.copy2(str(_dbf), str(_dest))
                print(f"[migrate] Copied {_dbf.name} → {_dest}")
        _legacy_backups = _legacy_data / "backups"
        if _legacy_backups.is_dir():
            _dest_backups = DATA_DIR / "backups"
            _dest_backups.mkdir(parents=True, exist_ok=True)
            for _bk in _legacy_backups.glob("*.db"):
                _bdest = _dest_backups / _bk.name
                if not _bdest.exists():
                    shutil.copy2(str(_bk), str(_bdest))
        print(f"[migrate] Legacy data/ migration complete. Data is now at: {DATA_DIR}")
        print(f"[migrate] You may delete the old '{_legacy_data}' folder once verified.")

    port = int(os.environ.get("LIBRARIUM_PORT", 5000))
    is_electron = os.environ.get("LIBRARIUM_ELECTRON") == "1"

    # ── Local startup migrations and backups ─────────────────────────────
    users_data = _load_users()
    if users_data["users"]:
        for _u in users_data["users"]:
            _set_active_user_db(_u["name"])
            validate_and_restore_db()
            _run_all_migrations()
            backup_database()
        _last = users_data.get("last_user", "")
        if _last and any(u["name"] == _last for u in users_data["users"]):
            _set_active_user_db(_last)
        else:
            _set_active_user_db(users_data["users"][0]["name"])
    elif DB_PATH.exists():
        validate_and_restore_db()
        backup_database()
        _run_all_migrations()

    app.run(
        debug=not is_electron,
        port=port,
        extra_files=None,
        exclude_patterns=["*/site-packages/*"],
    )
