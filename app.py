from __future__ import annotations

import os
from functools import lru_cache
import json
import threading
import time
import hashlib
import re
import hmac
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask, jsonify, render_template, render_template_string, request, redirect, Response, session
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import and_
from sqlalchemy.orm import aliased


def normalize_database_url(value: str) -> str:
    if value.startswith("postgres://"):
        return value.replace("postgres://", "postgresql://", 1)
    return value


GAME_TZ = ZoneInfo("Europe/Moscow")


def game_date(value):
    """Дата отчёта по игровому времени (МСК), даже если БД вернула naive UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(GAME_TZ).date()


def _as_utc(value):
    """PostgreSQL/SQLite могут вернуть дату без информации о часовом поясе."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


app = Flask(__name__)

# Секрет для подписанной служебной cookie выводится из WEKINGS_PASSWORD.
# Сам пароль в cookie и HTML никогда не сохраняется.
app.secret_key = hashlib.sha256((os.getenv("WEKINGS_PASSWORD", "") + "|wekings-admin-session").encode()).digest()
database_url = normalize_database_url(os.getenv("DATABASE_URL", "sqlite:///wekings.db"))
app.config["SQLALCHEMY_DATABASE_URI"] = database_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
if database_url.startswith("postgresql"):
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
        "pool_pre_ping": True,
        "pool_recycle": 120,
        "pool_size": 3,
        "max_overflow": 2,
        "pool_use_lifo": True,
        "connect_args": {
            "keepalives": 1,
            "keepalives_idle": 30,
            "keepalives_interval": 10,
            "keepalives_count": 3,
        },
    }
db = SQLAlchemy(app)

_last_attack_debug = {}
_snapshot_cleanup_lock = threading.Lock()
_snapshot_cleanup_last_run = 0.0

# Храним все почасовые снимки только за свежий период. Старше него
# достаточно одного (последнего) снимка за календарный день для истории.
SNAPSHOT_KEEP_ALL_DAYS = max(7, int(os.getenv("SNAPSHOT_KEEP_ALL_DAYS", "30")))
SNAPSHOT_KEEP_DAILY_DAYS = max(30, int(os.getenv("SNAPSHOT_KEEP_DAILY_DAYS", "90")))
SNAPSHOT_CLEANUP_BATCHES_PER_COMMIT = max(1, int(os.getenv("SNAPSHOT_CLEANUP_BATCHES_PER_COMMIT", "10")))


class Player(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    nickname = db.Column(db.String(160), nullable=False, index=True)
    level = db.Column(db.Integer)
    glory = db.Column(db.BigInteger)
    power = db.Column(db.BigInteger)
    defense = db.Column(db.BigInteger)
    agility = db.Column(db.BigInteger)
    mastery = db.Column(db.BigInteger)
    vitality = db.Column(db.BigInteger)
    stat_sum = db.Column(db.BigInteger)
    wins = db.Column(db.BigInteger)
    losses = db.Column(db.BigInteger)
    dragon_wins = db.Column(db.BigInteger)
    serpent_wins = db.Column(db.BigInteger)
    beasts_killed = db.Column(db.BigInteger)
    silver_stolen = db.Column(db.BigInteger)
    silver_lost = db.Column(db.BigInteger)
    crystals_stolen = db.Column(db.BigInteger)
    crystals_lost = db.Column(db.BigInteger)
    bandit_wins = db.Column(db.BigInteger)
    mine = db.Column(db.BigInteger)
    crusade = db.Column(db.BigInteger)
    quests = db.Column(db.BigInteger)
    pet_fights = db.Column(db.BigInteger)
    pet_kills = db.Column(db.BigInteger)
    garden = db.Column(db.BigInteger)
    goblins = db.Column(db.BigInteger)
    lord_wins = db.Column(db.BigInteger)
    undead_wins = db.Column(db.BigInteger)
    heroes_wins = db.Column(db.BigInteger)
    serpent_fights = db.Column(db.BigInteger)
    sent_gifts = db.Column(db.BigInteger)
    fishing = db.Column(db.BigInteger)
    dragon_kills = db.Column(db.BigInteger)
    serpent_kills = db.Column(db.BigInteger)
    clan = db.Column(db.String(160))
    brotherhood = db.Column(db.String(160))
    last_activity = db.Column(db.String(80))
    scanned_at = db.Column(db.DateTime(timezone=True), nullable=False)
    previous_glory = db.Column(db.BigInteger)
    previous_stat_sum = db.Column(db.BigInteger)

    @property
    def glory_gain(self):
        if self.previous_glory is None or self.glory is None:
            return None
        return self.glory - self.previous_glory

    @property
    def stats_gain(self):
        if self.previous_stat_sum is None or self.stat_sum is None:
            return None
        return self.stat_sum - self.previous_stat_sum


class ScanState(db.Model):
    id = db.Column(db.Integer, primary_key=True, default=1)
    running = db.Column(db.Boolean, default=False, nullable=False)
    current_player_id = db.Column(db.Integer, default=1, nullable=False)
    max_player_id = db.Column(db.Integer, default=0, nullable=False)
    found_players = db.Column(db.Integer, default=0, nullable=False)
    started_at = db.Column(db.DateTime(timezone=True))
    finished_at = db.Column(db.DateTime(timezone=True))
    last_error = db.Column(db.Text)


class GameAttackState(db.Model):
    id = db.Column(db.Integer, primary_key=True, default=1)
    fetched_at = db.Column(db.DateTime(timezone=True))
    game_time = db.Column(db.DateTime(timezone=True))
    dragon_at = db.Column(db.DateTime(timezone=True))
    serpent_at = db.Column(db.DateTime(timezone=True))
    dragon_raw = db.Column(db.String(200))
    serpent_raw = db.Column(db.String(200))
    weather_at = db.Column(db.DateTime(timezone=True))
    weather_raw = db.Column(db.String(240))
    last_error = db.Column(db.Text)


class GuestSessionState(db.Model):
    base_url = db.Column(db.String(255), primary_key=True)
    cookies_json = db.Column(db.Text, nullable=False, default="[]")
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False)


class LowLevelPlayer(db.Model):
    """ID игрока 1–4 уровня, который можно временно не перепроверять."""
    player_id = db.Column(db.Integer, primary_key=True)
    level = db.Column(db.Integer, nullable=False)
    checked_at = db.Column(db.DateTime(timezone=True), nullable=False, index=True)


class GardenEvent(db.Model):
    """События «Участок», собранные из раздела «Прочее»."""
    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    player_id = db.Column(db.Integer, nullable=False, index=True)
    event_at = db.Column(db.DateTime(timezone=True), nullable=False, index=True)
    title = db.Column(db.String(80), nullable=False, default="Участок")
    text = db.Column(db.Text, nullable=False)
    source_page = db.Column(db.Integer, nullable=False, default=1)
    collected_at = db.Column(db.DateTime(timezone=True), nullable=False)


class ArenaEvent(db.Model):
    """События «Сражение на арене» с разбивкой по сопернику."""
    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    player_id = db.Column(db.Integer, nullable=False, index=True)
    event_at = db.Column(db.DateTime(timezone=True), nullable=False, index=True)
    opponent = db.Column(db.String(160), nullable=False, index=True)
    direction = db.Column(db.String(16), nullable=False)  # outgoing / incoming
    silver = db.Column(db.BigInteger, nullable=False, default=0)
    crystals = db.Column(db.BigInteger, nullable=False, default=0)
    glory = db.Column(db.BigInteger, nullable=False, default=0)
    text = db.Column(db.Text, nullable=False)
    source_page = db.Column(db.Integer, nullable=False, default=1)
    collected_at = db.Column(db.DateTime(timezone=True), nullable=False)


class DailyTopCache(db.Model):
    """Готовые дневные результаты топов. Считаются один раз и хранятся в БД."""
    __table_args__ = (
        db.UniqueConstraint("report_date", "kind", name="uq_daily_top_cache_date_kind"),
        db.Index("ix_daily_top_cache_kind_date", "kind", "report_date"),
    )
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    report_date = db.Column(db.Date, nullable=False)
    kind = db.Column(db.String(20), nullable=False)  # today / yesterday
    payload = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False)


class SnapshotBatch(db.Model):
    """Одна строка на готовый снимок игроков.

    Нужна, чтобы списки дат/снимков не сканировали огромную player_snapshot.
    """
    batch_at = db.Column(db.DateTime(timezone=True), primary_key=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False)


class PlayerSnapshot(db.Model):
    __table_args__ = (
        db.UniqueConstraint("player_id", "batch_at", name="uq_player_snapshot_batch"),
        db.Index("ix_snapshot_batch_player", "batch_at", "player_id"),
    )
    id = db.Column(db.BigInteger, primary_key=True)
    # Не создаём отдельные индексы player_id и batch_at: они дублируют
    # более полезные составные индексы ниже и занимают сотни MB на миллионах строк.
    player_id = db.Column(db.Integer, nullable=False)
    batch_at = db.Column(db.DateTime(timezone=True), nullable=False)
    nickname = db.Column(db.String(160), nullable=False)
    level = db.Column(db.Integer)
    glory = db.Column(db.BigInteger)
    power = db.Column(db.BigInteger)
    defense = db.Column(db.BigInteger)
    agility = db.Column(db.BigInteger)
    mastery = db.Column(db.BigInteger)
    vitality = db.Column(db.BigInteger)
    stat_sum = db.Column(db.BigInteger)
    wins = db.Column(db.BigInteger)
    losses = db.Column(db.BigInteger)
    dragon_wins = db.Column(db.BigInteger)
    serpent_wins = db.Column(db.BigInteger)
    beasts_killed = db.Column(db.BigInteger)
    silver_stolen = db.Column(db.BigInteger)
    silver_lost = db.Column(db.BigInteger)
    crystals_stolen = db.Column(db.BigInteger)
    crystals_lost = db.Column(db.BigInteger)
    bandit_wins = db.Column(db.BigInteger)
    mine = db.Column(db.BigInteger)
    crusade = db.Column(db.BigInteger)
    quests = db.Column(db.BigInteger)
    pet_fights = db.Column(db.BigInteger)
    pet_kills = db.Column(db.BigInteger)
    garden = db.Column(db.BigInteger)
    goblins = db.Column(db.BigInteger)
    lord_wins = db.Column(db.BigInteger)
    undead_wins = db.Column(db.BigInteger)
    heroes_wins = db.Column(db.BigInteger)
    serpent_fights = db.Column(db.BigInteger)
    sent_gifts = db.Column(db.BigInteger)
    fishing = db.Column(db.BigInteger)
    dragon_kills = db.Column(db.BigInteger)
    serpent_kills = db.Column(db.BigInteger)
    clan = db.Column(db.String(160))
    brotherhood = db.Column(db.String(160))


with app.app_context():
    # Keep web startup lightweight. Schema migrations and index creation used
    # to run during Gunicorn import and could wait on PostgreSQL locks while a
    # scan was writing thousands of rows. That made Render report
    # "No open ports detected" and the whole site appear frozen.
    #
    # The current production database already contains the schema. If a new
    # database is ever created from scratch, set DB_INIT_ON_BOOT=true once.
    if os.getenv("DB_INIT_ON_BOOT", "false").lower() == "true":
        db.create_all()

    scan_state = db.session.get(ScanState, 1)
    if scan_state is None:
        scan_state = ScanState(id=1)
        db.session.add(scan_state)
    else:
        scan_state.running = False

    if db.session.get(GameAttackState, 1) is None:
        db.session.add(GameAttackState(id=1))
    db.session.commit()


def load_guest_cookies(base_url):
    with app.app_context():
        saved = db.session.get(GuestSessionState, base_url)
        if saved is None:
            return []
        try:
            return json.loads(saved.cookies_json)
        except (TypeError, ValueError):
            return []


def save_guest_cookies(base_url, records):
    with app.app_context():
        saved = db.session.get(GuestSessionState, base_url)
        if saved is None:
            saved = GuestSessionState(base_url=base_url)
            db.session.add(saved)
        saved.cookies_json = json.dumps(records, ensure_ascii=False)
        saved.updated_at = datetime.now(timezone.utc)
        db.session.commit()


from scraper import configure_guest_cookie_storage
configure_guest_cookie_storage(load_guest_cookies, save_guest_cookies)


SORT_FIELDS = {
    "glory": "glory",
    "power": "power",
    "defense": "defense",
    "agility": "agility",
    "mastery": "mastery",
    "vitality": "vitality",
    "stat_sum": "stat_sum",
    "wins": "wins",
    "losses": "losses",
    "dragon_wins": "dragon_wins",
    "serpent_wins": "serpent_wins",
    "beasts_killed": "beasts_killed",
    "silver_stolen": "silver_stolen",
    "silver_lost": "silver_lost",
    "crystals_stolen": "crystals_stolen",
    "crystals_lost": "crystals_lost",
    "bandit_wins": "bandit_wins",
    "mine": "mine",
    "crusade": "crusade",
    "quests": "quests",
    "pet_fights": "pet_fights",
    "pet_kills": "pet_kills",
    "garden": "garden",
    "goblins": "goblins",
    "lord_wins": "lord_wins",
    "undead_wins": "undead_wins",
    "heroes_wins": "heroes_wins",
    "serpent_fights": "serpent_fights",
    "sent_gifts": "sent_gifts",
    "fishing": "fishing",
    "dragon_kills": "dragon_kills",
    "serpent_kills": "serpent_kills",
}


@app.get("/")
def index():
    return render_template("index.html", is_admin=_admin_allowed())


@app.get("/health")
def health():
    return jsonify(ok=True)


WEKINGS_LOGIN_HTML = r"""
<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Админ · WEKINGS</title><style>body{font-family:Arial,sans-serif;max-width:560px;margin:40px auto;padding:0 18px;background:#111;color:#eee}input,button{width:100%;box-sizing:border-box;padding:12px;margin:7px 0;border-radius:8px;border:1px solid #555}button{font-weight:700;cursor:pointer}.ok{color:#78d878}.err{color:#ff7777}.hint{color:#bbb;line-height:1.45}.captcha{display:block;max-width:100%;margin:15px auto;background:#fff;border-radius:8px}</style></head>
<body><h2>Закрытая авторизация WEKINGS</h2>
{% if ok %}<p class="ok">✓ Сессия активна. Ничего делать не нужно.</p><form method="post" action="/admin/wekings-scan-now"><button>Обновить статистику сейчас</button></form>{% else %}<p class="err">Сессия WEKINGS неактивна.</p><p class="hint">Логин и пароль берутся сервером из секретов Render и на эту страницу не передаются. Вам нужно только решить CAPTCHA.</p>{% endif %}
{% if error %}<p class="err">{{ error }}</p>{% endif %}{% if saved %}<p class="ok">✓ Вход выполнен. API вернул игроков: {{ saved }}</p>{% endif %}
{% if not ok %}{% if captcha %}<img class="captcha" src="{{ captcha }}" alt="CAPTCHA"><form method="post"><input type="hidden" name="action" value="login"><input name="captcha" autocomplete="off" placeholder="Введите код с картинки" required><button>Войти в WEKINGS</button></form>{% endif %}<form method="post"><input type="hidden" name="action" value="captcha"><button>Получить новую CAPTCHA</button></form>{% endif %}
<p><a href="/" style="color:#9cf">← На сайт статистики</a></p></body></html>
"""


def _admin_allowed():
    return session.get("wekings_admin") is True


def _check_game_password(value: str) -> bool:
    expected = os.getenv("WEKINGS_PASSWORD", "")
    return bool(expected and hmac.compare_digest(value or "", expected))


ADMIN_UNLOCK_HTML = r"""
<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Вход · WEKINGS</title><style>body{font-family:Arial,sans-serif;max-width:560px;margin:40px auto;padding:0 18px;background:#111;color:#eee}input,button{width:100%;box-sizing:border-box;padding:12px;margin:7px 0;border-radius:8px;border:1px solid #555}button{font-weight:700;cursor:pointer}.err{color:#ff7777}.hint{color:#bbb;line-height:1.45}</style></head>
<body><h2>Закрытая страница WEKINGS</h2><p class="hint">Введите только пароль от вашего аккаунта WEKINGS.</p>
{% if error %}<p class="err">{{ error }}</p>{% endif %}
<form method="post"><input type="password" name="game_password" autocomplete="current-password" placeholder="Пароль WEKINGS" required><button>Войти</button></form>
<p><a href="/" style="color:#9cf">← На сайт статистики</a></p></body></html>
"""


def _admin_required():
    if _admin_allowed():
        return None
    return redirect("/wekings-login")

from war_admin import register_public_wars
from war_scan import setup as setup_wars, schedule as schedule_wars
war_cache, scan_wars = setup_wars(app, db, Player)
register_public_wars(app, Player, war_cache)

def _format_bytes(value):
    try:
        value = float(value or 0)
    except (TypeError, ValueError):
        value = 0.0
    units = ("B", "KB", "MB", "GB", "TB")
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024


@app.get("/admin/db-usage")
def admin_db_usage():
    denied = _admin_required()
    if denied:
        return denied
    if db.engine.dialect.name != "postgresql":
        return render_template_string("<main><h2>🗄️ Использование базы</h2><p>Детальная статистика доступна для PostgreSQL.</p><p><a href='/'>← На сайт статистики</a></p></main>")
    try:
        db_name = db.session.execute(db.text("SELECT current_database()")).scalar()
        total_bytes = db.session.execute(db.text("SELECT pg_database_size(current_database())")).scalar() or 0
        table_rows = db.session.execute(db.text("""
            SELECT c.relname AS table_name, c.reltuples::bigint AS estimated_rows,
                   pg_relation_size(c.oid) AS table_bytes, pg_indexes_size(c.oid) AS index_bytes,
                   pg_total_relation_size(c.oid) AS total_bytes
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r','m') AND n.nspname NOT IN ('pg_catalog','information_schema')
            ORDER BY pg_total_relation_size(c.oid) DESC
        """)).mappings().all()
        index_rows = db.session.execute(db.text("""
            SELECT
                s.schemaname,
                s.relname,
                s.indexrelname,
                pg_relation_size(s.indexrelid) AS bytes,
                s.idx_scan,
                s.idx_tup_read,
                s.idx_tup_fetch,
                i.indisunique,
                i.indisprimary,
                pg_get_indexdef(s.indexrelid) AS indexdef,
                COALESCE((
                    SELECT string_agg(a.attname, ', ' ORDER BY k.ord)
                    FROM unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord)
                    JOIN pg_attribute a
                      ON a.attrelid = i.indrelid AND a.attnum = k.attnum
                    WHERE k.attnum > 0
                ), 'выражение/служебный') AS columns,
                EXISTS (
                    SELECT 1 FROM pg_constraint c
                    WHERE c.conindid = s.indexrelid
                ) AS backs_constraint,
                COALESCE((
                    SELECT string_agg(c.conname, ', ' ORDER BY c.conname)
                    FROM pg_constraint c
                    WHERE c.conindid = s.indexrelid
                ), '') AS constraint_names
            FROM pg_stat_user_indexes s
            JOIN pg_index i ON i.indexrelid = s.indexrelid
            ORDER BY pg_relation_size(s.indexrelid) DESC
            LIMIT 40
        """)).mappings().all()
        rows = [{"name":r["table_name"],"rows":int(r["estimated_rows"] or 0),"table":_format_bytes(r["table_bytes"]),"indexes":_format_bytes(r["index_bytes"]),"total":_format_bytes(r["total_bytes"])} for r in table_rows]
        indexes = []
        for r in index_rows:
            protected = bool(r["indisprimary"] or r["backs_constraint"])
            if protected:
                action = "НЕ ТРОГАТЬ"
            elif int(r["idx_scan"] or 0) == 0:
                action = "Кандидат на проверку"
            else:
                action = "Оставить / проверить"
            indexes.append({
                "table": r["relname"],
                "name": r["indexrelname"],
                "size": _format_bytes(r["bytes"]),
                "columns": r["columns"],
                "unique": bool(r["indisunique"]),
                "primary": bool(r["indisprimary"]),
                "constraint": bool(r["backs_constraint"]),
                "constraint_names": r["constraint_names"],
                "scans": int(r["idx_scan"] or 0),
                "reads": int(r["idx_tup_read"] or 0),
                "definition": r["indexdef"],
                "action": action,
            })
        checked_at = datetime.now(ZoneInfo("Europe/Chisinau")).strftime("%d.%m.%Y %H:%M:%S")
        storage_pct = min(100, round((total_bytes/(5*1024**3))*100,1))
        batch_info = db.session.execute(db.text("""
            SELECT COUNT(*)::bigint AS batch_count, MIN(batch_at) AS oldest_batch, MAX(batch_at) AS newest_batch
            FROM snapshot_batch
        """)).mappings().first() or {}
        oldest_batch = batch_info.get("oldest_batch")
        newest_batch = batch_info.get("newest_batch")
        return render_template(
            "db_usage.html",
            db_name=db_name, total_size=_format_bytes(total_bytes), storage_pct=storage_pct,
            rows=rows, indexes=indexes, checked_at=checked_at,
            keep_all_days=SNAPSHOT_KEEP_ALL_DAYS, keep_daily_days=SNAPSHOT_KEEP_DAILY_DAYS,
            batch_count=int(batch_info.get("batch_count") or 0),
            oldest_batch=oldest_batch, newest_batch=newest_batch,
        )
    except Exception as exc:
        db.session.rollback()
        app.logger.exception("DB usage page failed")
        return render_template_string("<main><h2>🗄️ Использование базы</h2><p>Ошибка чтения статистики: {{ error }}</p><p><a href='/'>← На сайт статистики</a></p></main>", error=str(exc)[:1000])


@app.route("/wekings-login", methods=["GET", "POST"])
def wekings_login():
    if not _admin_allowed():
        error = None
        if request.method == "POST":
            if _check_game_password(request.form.get("game_password", "")):
                session["wekings_admin"] = True
                return redirect("/admin/wekings-login")
            error = "Неверный пароль WEKINGS"
        return render_template_string(ADMIN_UNLOCK_HTML, error=error)
    return redirect("/admin/wekings-login")


@app.route("/admin/wekings-login", methods=["GET", "POST"])
def admin_wekings_login():
    denied = _admin_required()
    if denied: return denied
    from scraper import api_auth_status, begin_password_login, finish_password_login
    error = None; saved = None; captcha = None
    ok = api_auth_status()
    if request.method == "POST" and not ok:
        try:
            if request.form.get("action") == "login":
                saved = finish_password_login(request.form.get("captcha", ""))
                ok = api_auth_status()
            else:
                captcha = begin_password_login()
        except Exception as exc:
            error = str(exc)
    return render_template_string(WEKINGS_LOGIN_HTML, ok=ok, error=error, saved=saved, captcha=captcha)


EVENTS_ADMIN_HTML = r"""
<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>WEKINGS — Анализ событий</title><link rel="stylesheet" href="/static/style.css?v=98">
<style>
.admin-events-page{max-width:1280px;margin:0 auto;padding:28px 22px 50px}.admin-events-title{display:flex;justify-content:space-between;align-items:center;gap:12px;margin:8px 0 14px}.admin-events-title h2{font: bold 28px Georgia;color:#f5ead0;margin:0}.admin-events-note{color:#9e9a91;font-size:13px}.admin-events-links{margin-bottom:14px}.admin-events-links a{color:#d9b95b}.admin-box{background:#10100f;border:1px solid #5c461c;border-radius:14px;padding:14px 16px;margin:12px 0}.admin-form{display:flex;align-items:end;gap:12px;flex-wrap:wrap}.admin-form label{display:flex;flex-direction:column;gap:6px;color:#aaa;font-size:12px}.admin-form input{height:42px;padding:9px 12px;border-radius:8px;border:1px solid #57451f;background:#171614;color:#f5f1e8;font-size:14px}.admin-primary,.admin-print{height:42px;border-radius:8px;border:1px solid #9a7725;font-weight:800;cursor:pointer}.admin-primary{background:linear-gradient(#e7c765,#b98b2c);padding:0 18px;color:#16120a}.admin-print{background:#171614;color:#e5c45d;padding:0 14px}.grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:9px}.stat{background:#171614;border:1px solid #2d281d;border-radius:9px;padding:10px;color:#b7b0a5;font-size:12px}.stat b{display:block;color:#f3e8cc;font-size:17px;margin-top:4px}.stat small{display:block;margin-top:5px;color:#9e9a91;font-size:11px}.err{color:#ef786d}.muted{color:#9e9a91}.event-row{border-top:1px solid #302a20;padding:7px 0;font-size:12px;color:#ddd}.event-row:first-child{border-top:0}@media(max-width:850px){.grid{grid-template-columns:repeat(2,1fr)}}@media(max-width:600px){.admin-events-page{padding:18px 12px}.grid{grid-template-columns:1fr}.admin-form{display:grid;grid-template-columns:1fr}.admin-events-title h2{font-size:22px}}
@media print{@page{size:A4;margin:8mm}body{background:#fff!important;color:#111!important}.admin-events-links,.admin-events-note,.admin-form,.site-header,.admin-print{display:none!important}.admin-box,.stat{background:white!important;color:#111!important;border-color:#ccc!important}.stat b{color:#111!important}}
</style></head><body class="dark"><main class="page admin-events-page">
<header class="site-header"><img class="site-mark" src="/static/wekings-gold.svg" alt=""><div class="site-heading"><p class="brand">WEKINGS</p><h1>Wekings Статистика</h1><p class="status"><i></i><span>Анализ событий авторизованного персонажа</span></p></div><a href="/" class="today-badge">На сайт</a></header>
<div class="admin-events-title"><h2>📊 Анализ событий персонажа</h2><span>⚔️</span></div><p class="admin-events-note">Сбор событий выбранного персонажа по ID из журнала WEKINGS.</p>
<p class="admin-events-links"><a href="/">← На сайт статистики</a> &nbsp; <a href="/admin/wekings-login">Авторизация WEKINGS</a> &nbsp; <a href="/admin/wekings-arena">⚔️ Арена</a> &nbsp; <a href="/admin/db-usage">🗄️ База данных</a> &nbsp; <a href="/admin/growth-report">📈 Отчёт по прокачке</a></p>
<div class="admin-box"><form method="post" action="/admin/wekings-events/collect" class="admin-form"><label>ID персонажа<input name="player_id" type="number" min="1" required value="{{ player_id or '' }}"></label><label>Период<select name="days"><option value="1" {{ 'selected' if days==1 else '' }}>24 часа</option><option value="3" {{ 'selected' if days==3 else '' }}>72 часа</option><option value="7" {{ 'selected' if days==7 else '' }}>7 дней</option></select></label><button class="admin-primary" type="submit">🚀 Сканировать события</button><button class="admin-print" type="button" onclick="window.print()">🖨 Печать A4</button></form>{% if error %}<p class="err">{{error}}</p>{% endif %}{% if result %}<p class="muted">Персонаж: <b>{{result.nickname or 'определён по сессии'}}</b> · ID {{result.player_id}} · Страниц арены: {{result.arena_pages}} · Участок: {{result.garden_count}} событий · Арена: {{result.arena_count}} событий</p>{% endif %}</div>
{% if result %}<div class="grid"><div class="stat">Всего событий<b>{{result.total_events}}</b></div><div class="stat">Арена · победы / поражения<b>{{result.arena_wins}} / {{result.arena_losses}}</b></div><div class="stat">Арена · серебро получено / потеряно<b>{{result.silver_out}} / {{result.silver_in}}</b></div><div class="stat">🐉 Дракон · атаки / урон<b>{{result.dragon_count}} / {{result.dragon_damage}}</b><small>Серебро {{result.dragon_silver}} · опыт {{result.dragon_xp}}</small></div><div class="stat">🐍 Морской Змей · атаки / урон<b>{{result.snake_count}} / {{result.snake_damage}}</b><small>Серебро {{result.snake_silver}} · мойва {{result.snake_fish}} · кристаллы {{result.snake_crystals}}</small></div><div class="stat">👑 Владыка Наёмников · атаки / урон<b>{{result.merc_count}} / {{result.merc_damage}}</b><small>Серебро {{result.merc_silver}}</small></div><div class="stat">🎣 Рыбалка · итоги<b>{{result.fishing_count}} записей</b><small>Рыб {{result.fishing_fish}} · серебро {{result.fishing_silver}} · золото {{result.fishing_gold}} · опыт {{result.fishing_xp}}</small></div><div class="stat">🌱 Участок<b>{{result.garden_count}} событий</b><small>Серебро {{result.garden_silver}} · кристаллы {{result.garden_crystals}}</small></div><div class="stat">🎁 Подарки / дополнительные награды<b>{{result.gifts}} / {{result.rewards}}</b><small>Отмычки {{result.lockpicks}}</small></div></div><div class="admin-box"><h3>📊 Краткая разбивка по категориям</h3>{% for cat,n in result.categories.items() %}<div class="event-row">{{cat}} <b style="float:right">{{n}}</b></div>{% endfor %}</div>{% endif %}
</main></body></html>"""


def _discover_authorized_player_id():
    """Best-effort self-ID discovery from the authenticated game's pages."""
    import requests
    from scraper import _session, BASE_URL, TIMEOUT, api_auth_status
    if not api_auth_status():
        raise PermissionError("Нет активной авторизации WEKINGS. Сначала откройте /admin/wekings-login.")
    s = _session(saved=True)
    try:
        for path in ("/", "/profile", "/heroes", "/town", "/account"):
            try:
                r=s.get(BASE_URL+path,timeout=TIMEOUT,allow_redirects=True)
                if r.status_code>=400 or "/login" in r.url: continue
                soup=BeautifulSoup(r.text,"html.parser")
                # Known-style profile/player links; avoid links to event history itself.
                for a in soup.find_all("a",href=True):
                    href=a["href"]
                    m=re.search(r"(?:/hero(?:es)?/|/profile/|/user/|/player/)(\d+)(?:[/?#]|$)",href,re.I)
                    if m: return int(m.group(1)), (a.get_text(" ",strip=True) or None)
                # Profile pages may render a player ID as data attribute.
                for attr in ("data-player-id","data-user-id"):
                    node=soup.find(attrs={attr:True})
                    if node and str(node.get(attr)).isdigit(): return int(node.get(attr)),None
            except Exception: continue
        raise RuntimeError("Сессия подтверждена, но ID персонажа не удалось определить автоматически на страницах игры. Не запускаю сбор с неверным ID.")
    finally: s.close()

@app.get("/admin/wekings-events")
def admin_wekings_events():
    denied = _admin_required()
    if denied: return denied
    return render_template_string(EVENTS_ADMIN_HTML, player_id=request.args.get("player_id", ""), days=3, error=None, result=None, garden_rows=[], arena_rows=[])

@app.post("/admin/wekings-events/collect")
def admin_wekings_events_collect():
    denied = _admin_required()
    if denied: return denied
    days=max(1,min(7,request.form.get("days",3,type=int) or 3))
    player_id=request.form.get("player_id", type=int)
    if not player_id:
        return render_template_string(EVENTS_ADMIN_HTML, player_id="", days=days, error="Введите ID персонажа", result=None, garden_rows=[], arena_rows=[])
    try:
        from scraper import fetch_other_events, fetch_arena_events
        discovered_nickname = None
        garden=fetch_other_events(player_id,days=days)
        arena=fetch_arena_events(player_id,days=days)
        now=datetime.now(timezone.utc); saved_g=saved_a=0
        for item in garden["events"]:
            if GardenEvent.query.filter_by(player_id=player_id,event_at=item["event_at"],text=item["text"]).first(): continue
            db.session.add(GardenEvent(player_id=player_id,event_at=item["event_at"],title=item.get("title", "Событие"),text=item["text"],source_page=item["page"],collected_at=now));saved_g+=1
        for item in arena["events"]:
            if ArenaEvent.query.filter_by(player_id=player_id,event_at=item["event_at"],text=item["text"]).first(): continue
            db.session.add(ArenaEvent(player_id=player_id,event_at=item["event_at"],opponent=item["opponent"],direction=item["direction"],silver=item["silver"],crystals=item["crystals"],glory=item["glory"],text=item["text"],source_page=item["page"],collected_at=now));saved_a+=1
        db.session.commit()
        garden_rows=GardenEvent.query.filter_by(player_id=player_id).filter(GardenEvent.event_at>=garden["cutoff"]).order_by(GardenEvent.event_at.desc()).limit(100).all()
        arena_rows=ArenaEvent.query.filter_by(player_id=player_id).filter(ArenaEvent.event_at>=arena["cutoff"]).order_by(ArenaEvent.event_at.desc()).limit(150).all()
        nickname=(db.session.get(Player,player_id).nickname if db.session.get(Player,player_id) else discovered_nickname or garden.get("nickname") or arena.get("nickname"))
        import re
        def num(pattern, text):
            m=re.search(pattern,text,re.I); return int(re.sub(r"\D", "", m.group(1)) or 0) if m else 0
        def sums(rows,pattern): return sum(num(pattern,e.text) for e in rows)
        oth=list(garden_rows); arena_list=list(arena_rows); texts=[e.text for e in oth]
        def match_rows(*terms): return [e for e in oth if any(t in (e.title+" "+e.text).casefold() for t in terms)]
        dragons=match_rows("дракон"); snakes=match_rows("морской змей"); mercs=match_rows("владыка наёмников")
        fishing=[e for e in oth if "итоги рыбалки" in e.text.casefold() or "рыбалка итоги" in (e.title+e.text).casefold()]
        gardens=match_rows("участок","культура","урожай")
        gifts=match_rows("подарок"); rewards=match_rows("дополнительная награда","награда")
        def total(rows,pattern): return sum(num(pattern,e.text) for e in rows)
        categories={}
        for e in oth:
            key=e.title or "Прочее"; categories[key]=categories.get(key,0)+1
        result={"player_id":player_id,"nickname":nickname,"total_events":len(oth)+len(arena_list),"arena_count":len(arena["events"]),"arena_pages":arena.get("pages",0),
          "arena_wins":sum(1 for e in arena_list if e.direction=="outgoing" and "побед" not in e.text.casefold() and "но соперник победил" not in e.text.casefold()),
          "arena_losses":sum(1 for e in arena_list if "соперник победил" in e.text.casefold() or e.direction=="incoming"),
          "silver_out":sum(e.silver for e in arena_list if e.direction=="outgoing"),"silver_in":sum(e.silver for e in arena_list if e.direction=="incoming"),"crystals":sum(e.crystals for e in arena_list),"glory":sum(e.glory for e in arena_list),
          "dragon_count":len(dragons),"dragon_damage":total(dragons,r"нанесли\s+дракону\s+([\d\s]+)\s+урона"),"dragon_silver":total(dragons,r"получили\s+([\d\s]+)\s+серебра"),"dragon_xp":total(dragons,r"([\d\s]+)\s+опыта"),
          "snake_count":len(snakes),"snake_damage":total(snakes,r"нанесли\s+морскому\s+змею\s+([\d\s]+)\s+урона"),"snake_silver":total(snakes,r"получили\s+([\d\s]+)\s+серебра"),"snake_fish":total(snakes,r"([\d\s]+)\s+мойв"),"snake_crystals":total(snakes,r"([\d\s]+)\s+кристалл"),
          "merc_count":len(mercs),"merc_damage":total(mercs,r"нанесли\s+([\d\s]+)\s+урона"),"merc_silver":total(mercs,r"получили\s+([\d\s]+)\s+серебра"),
          "fishing_count":len(fishing),"fishing_fish":total(fishing,r"рыб\s*[—:-]\s*([\d\s]+)"),"fishing_silver":total(fishing,r"серебра\s*[—:-]\s*([\d\s]+)"),"fishing_gold":total(fishing,r"золота\s*[—:-]\s*([\d\s]+)"),"fishing_xp":total(fishing,r"опыт\s*[—:-]\s*([\d\s]+)"),
          "garden_count":len(gardens),"garden_silver":total(gardens,r"([\d\s]+)\s+серебра"),"garden_crystals":total(gardens,r"([\d\s]+)\s+кристалл"),"gifts":len(gifts),"rewards":len(rewards),"lockpicks":total(rewards,r"([\d\s]+)\s+алмазн[а-я ]*отмыч"),"categories":categories,"saved":saved_g+saved_a}

        gr=[]
        ar=[]
        return render_template_string(EVENTS_ADMIN_HTML,player_id=player_id,days=days,error=None,result=result,garden_rows=gr,arena_rows=ar)
    except Exception as exc:
        db.session.rollback();app.logger.exception("WEKINGS events report collection failed")
        return render_template_string(EVENTS_ADMIN_HTML,player_id=player_id,days=days,error=str(exc)[:1000],result=None,garden_rows=[],arena_rows=[])


@app.post("/admin/wekings-scan-now")
def admin_wekings_scan_now():
    denied = _admin_required()
    if denied: return denied
    state = db.session.get(ScanState, 1)
    if not state.running:
        start_scan_thread()
    # Ручное обновление статистики также принудительно обновляет Монаха.
    # Это исключение из суточного лимита и срабатывает только по нажатию пользователя.
    start_attack_thread()

    return redirect("/admin/wekings-login")


@app.post("/wekings-scan-now")
def old_wekings_scan_now():
    denied = _admin_required()
    if denied: return denied
    return redirect("/admin/wekings-login")




def parse_date_for_api(value, fallback):
    if not value:
        return fallback
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return fallback

def _activity_scores(totals):
    """Equal weight per category. Equal positive gains receive equal ranks."""
    from collections import Counter
    from fractions import Fraction

    scores = {pid: 0 for pid, values in totals.items() if any(values)}
    for idx in range(4):
        counts = Counter(totals[pid][idx] for pid in scores if totals[pid][idx])
        size = sum(counts.values())
        ranks = {0: 0}
        cumulative = 0
        for amount in sorted(counts):
            cumulative += counts[amount]
            ranks[amount] = Fraction(cumulative, size)
        for pid in scores:
            scores[pid] += ranks[totals[pid][idx]]
    return tuple(sorted(scores, key=lambda pid: (-scores[pid], pid))[:1000])


@lru_cache(maxsize=16)
def _active_players(batches):
    """Newest first. Only players present at the end of the period qualify."""
    p = PlayerSnapshot
    totals = {}
    newer = {}
    for index, batch in enumerate(batches):
        rows = db.session.query(
            p.player_id, p.wins, p.losses, p.glory, p.silver_stolen,
            p.silver_lost, p.stat_sum,
        ).filter(p.batch_at == batch).yield_per(1000)
        for pid, *values in rows:
            if index == 0:
                totals[pid] = [0, 0, 0, 0]
            elif pid not in totals:
                continue
            if pid in newer:
                delta = [max(0, end - start) if None not in (end, start) else 0
                         for end, start in zip(newer[pid], values)]
                gains = totals[pid]
                gains[0] += delta[0] + delta[1]
                gains[1] += delta[2]
                gains[2] += delta[3] + delta[4]
                gains[3] += delta[5]
            newer[pid] = values
    return _activity_scores(totals)


def _ranking_ids(end, dates=None):
    """Use the same seven-day cohort for every ranking ending at this snapshot."""
    if dates is None:
        dates = completed_snapshot_dates()
    end_day = game_date(end)
    batches = (end,) + tuple(
        dt for dt in dates if 1 <= (end_day - game_date(dt)).days <= 7
    )
    return _active_players(batches)


@app.get("/api/players")
def api_players():
    page = max(1, request.args.get("page", 1, type=int))
    per_page = min(100, max(10, request.args.get("per_page", 50, type=int)))
    metric = request.args.get("sort", "power")
    mode = request.args.get("mode", "general")
    query = request.args.get("q", "").strip()
    level = request.args.get("level", type=int)
    field_name = SORT_FIELDS.get(metric, "power")
    # В список попадают только завершённые и достаточно полные снимки.
    # Это не позволяет ошибочному сбору из 2 000 игроков заменить обычный
    # отчёт примерно на 8 000 игроков.
    dates = completed_snapshot_dates()
    if not dates:
        max_level = db.session.query(db.func.max(Player.level)).scalar() or 44
        return jsonify(players=[], page=page, pages=0, total=0, dates=[], max_level=max_level)

    def parse_date(value, fallback):
        if not value:
            return fallback
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return fallback

    date_to = parse_date(request.args.get("to"), dates[0])
    max_level = (
        db.session.query(db.func.max(PlayerSnapshot.level))
        .filter(PlayerSnapshot.batch_at == date_to)
        .scalar()
        or 44
    )
    if mode == "best":
        cutoff = date_to - timedelta(days=30)
        eligible = [value for value in dates if cutoff <= value <= date_to]
        date_from = eligible[-1] if eligible else dates[-1]
    else:
        date_from = parse_date(
            request.args.get("from"),
            dates[1] if len(dates) > 1 else dates[0],
        )

    if mode == "general" and metric == "power":
        # Rank all measured players within the selected level before pagination.
        strongest = db.session.query(PlayerSnapshot.player_id).filter(
            PlayerSnapshot.batch_at == date_to, PlayerSnapshot.power.isnot(None)
        )
        if level:
            strongest = strongest.filter(PlayerSnapshot.level == level)
        ranking_ids = [row.player_id for row in strongest.order_by(
            PlayerSnapshot.power.desc(), PlayerSnapshot.player_id
        ).limit(1000)]
    else:
        ranking_ids = _ranking_ids(date_to, dates)

    if mode not in {"growth", "best"}:
        current_query = PlayerSnapshot.query.filter_by(batch_at=date_to)
        if query:
            current_query = current_query.filter(
                PlayerSnapshot.nickname.ilike(f"%{query}%")
            )
        current_query = current_query.filter(PlayerSnapshot.player_id.in_(ranking_ids))
        if level:
            current_query = current_query.filter(PlayerSnapshot.level == level)
        sort_column = getattr(PlayerSnapshot, field_name)
        if not query and not level and page >= 1:
            offset = (page - 1) * per_page
            items = (current_query.order_by(sort_column.desc().nullslast(), PlayerSnapshot.player_id)
                     .offset(offset).limit(per_page).all())
            total = len(ranking_ids)
            pages = max(1, (total + per_page - 1) // per_page)
            result_page = page
        else:
            result = current_query.order_by(
                sort_column.desc().nullslast(), PlayerSnapshot.player_id
            ).paginate(page=page, per_page=per_page, error_out=False)
            items = result.items
            total = result.total
            pages = result.pages
            result_page = result.page

        previous_date = dates[1] if len(dates) > 1 else dates[0]
        player_ids = [player.player_id for player in items]
        previous_values = {}
        if player_ids:
            previous_values = dict(
                db.session.query(
                    PlayerSnapshot.player_id,
                    getattr(PlayerSnapshot, field_name),
                )
                .filter(
                    PlayerSnapshot.batch_at == previous_date,
                    PlayerSnapshot.player_id.in_(player_ids),
                )
                .all()
            )

        def player_payload(player):
            current_value = getattr(player, field_name)
            previous_value = previous_values.get(player.player_id)
            gain = (
                current_value - previous_value
                if current_value is not None and previous_value is not None
                else None
            )
            return {
                "id": player.player_id,
                "nickname": player.nickname,
                "level": player.level,
                "glory": player.glory,
                "glory_gain": gain if metric == "glory" else None,
                "power": player.power,
                "defense": player.defense,
                "agility": player.agility,
                "mastery": player.mastery,
                "vitality": player.vitality,
                "stat_sum": player.stat_sum,
                "stats_gain": gain if metric == "stat_sum" else None,
                "wins": player.wins,
                "losses": player.losses,
                "dragon_wins": player.dragon_wins,
                "serpent_wins": player.serpent_wins,
                "beasts_killed": player.beasts_killed,
                "silver_stolen": player.silver_stolen,
                "silver_lost": player.silver_lost,
                "crystals_stolen": player.crystals_stolen,
                "crystals_lost": player.crystals_lost,
                "bandit_wins": player.bandit_wins,
                "mine": player.mine,
                "crusade": player.crusade,
                "quests": player.quests,
                "pet_fights": player.pet_fights,
                "pet_kills": player.pet_kills,
                "garden": player.garden,
                "goblins": player.goblins,
                "lord_wins": player.lord_wins,
                "undead_wins": player.undead_wins,
                "heroes_wins": player.heroes_wins,
                "serpent_fights": player.serpent_fights,
                "sent_gifts": player.sent_gifts,
                "fishing": player.fishing,
                "dragon_kills": player.dragon_kills,
                "serpent_kills": player.serpent_kills,
                "gain": gain,
                "clan": player.clan,
                "brotherhood": player.brotherhood,
                "profile_url": (
                    "https://playwekings.mobi/hero/detail?player="
                    f"{player.player_id}"
                ),
            }

        return jsonify(
            players=[player_payload(player) for player in items],
            page=result_page,
            pages=pages,
            total=total,
            dates=[value.isoformat() for value in dates],
            date_from=previous_date.isoformat(),
            date_to=date_to.isoformat(),
            max_level=max_level,
        )

    current = aliased(PlayerSnapshot)
    previous = aliased(PlayerSnapshot)
    value_column = getattr(current, field_name)
    previous_column = getattr(previous, field_name)
    gain_column = value_column - previous_column
    statement = db.session.query(current, gain_column.label("gain"))
    if mode in {"growth", "best"}:
        statement = statement.join(
            previous,
            and_(
                previous.player_id == current.player_id,
                previous.batch_at == date_from,
            ),
        )
    else:
        statement = statement.outerjoin(
            previous,
            and_(
                previous.player_id == current.player_id,
                previous.batch_at == (dates[1] if len(dates) > 1 else dates[0]),
            ),
        )
    statement = statement.filter(current.batch_at == date_to)
    if query:
        statement = statement.filter(current.nickname.ilike(f"%{query}%"))
    statement = statement.filter(current.player_id.in_(ranking_ids))
    if level:
        statement = statement.filter(current.level == level)
    if mode in {"growth", "best"}:
        statement = statement.filter(gain_column > 0).order_by(gain_column.desc().nullslast(), current.player_id)
    else:
        statement = statement.order_by(value_column.desc().nullslast())
    result = statement.paginate(page=page, per_page=per_page, error_out=False)

    return jsonify(
        players=[
            {
                "id": p.player_id,
                "nickname": p.nickname,
                "level": p.level,
                "glory": p.glory,
                "glory_gain": gain if metric == "glory" else None,
                "power": p.power,
                "defense": p.defense,
                "agility": p.agility,
                "mastery": p.mastery,
                "vitality": p.vitality,
                "stat_sum": p.stat_sum,
                "stats_gain": gain if metric == "stat_sum" else None,
                "wins": p.wins,
                "losses": p.losses,
                "dragon_wins": p.dragon_wins,
                "serpent_wins": p.serpent_wins,
                "beasts_killed": p.beasts_killed,
                "silver_stolen": p.silver_stolen,
                "silver_lost": p.silver_lost,
                "crystals_stolen": p.crystals_stolen,
                "crystals_lost": p.crystals_lost,
                "bandit_wins": p.bandit_wins,
                "mine": p.mine,
                "crusade": p.crusade,
                "quests": p.quests,
                "pet_fights": p.pet_fights,
                "pet_kills": p.pet_kills,
                "garden": p.garden,
                "goblins": p.goblins,
                "lord_wins": p.lord_wins,
                "undead_wins": p.undead_wins,
                "heroes_wins": p.heroes_wins,
                "serpent_fights": p.serpent_fights,
                "sent_gifts": p.sent_gifts,
                "fishing": p.fishing,
                "dragon_kills": p.dragon_kills,
                "serpent_kills": p.serpent_kills,
                "gain": gain,
                "clan": p.clan,
                "brotherhood": p.brotherhood,
                "profile_url": f"https://playwekings.mobi/hero/detail?player={p.player_id}",
            }
            for p, gain in result.items
        ],
        page=result.page,
        pages=result.pages,
        total=result.total,
        dates=[value.isoformat() for value in dates],
        date_from=date_from.isoformat(),
        date_to=date_to.isoformat(),
        max_level=max_level,
    )





@app.get("/api/level-groups")
def api_level_groups():
    """Сводка Едины по уровням. Игроки внутри уровня подгружаются лениво."""
    dates = completed_snapshot_dates()
    if not dates:
        return jsonify(ready=False, levels=[])

    date_to = parse_date_for_api(request.args.get("to"), dates[0])
    previous_date = next((dt for dt in dates if game_date(dt) < game_date(date_to)), None)
    query = request.args.get("q", "").strip().lower()

    current_rows = db.session.query(
        PlayerSnapshot.player_id,
        PlayerSnapshot.nickname,
        PlayerSnapshot.level,
        PlayerSnapshot.power,
    ).filter(PlayerSnapshot.batch_at == date_to).all()

    previous_rows = []
    if previous_date:
        previous_rows = db.session.query(
            PlayerSnapshot.player_id,
            PlayerSnapshot.nickname,
            PlayerSnapshot.level,
        ).filter(PlayerSnapshot.batch_at == previous_date).all()

    current_by_id = {row.player_id: row for row in current_rows}
    previous_by_id = {row.player_id: row for row in previous_rows}

    levels = {}
    for row in current_rows:
        if row.level is None:
            continue
        if query and query not in (row.nickname or "").lower():
            continue
        levels.setdefault(int(row.level), {"count": 0, "up": [], "down": []})["count"] += 1

    if previous_date:
        for player_id, cur in current_by_id.items():
            prev = previous_by_id.get(player_id)
            if not prev or cur.level is None or prev.level is None or cur.level <= prev.level:
                continue
            if query and query not in (cur.nickname or "").lower():
                continue
            levels.setdefault(int(cur.level), {"count": 0, "up": [], "down": []})["up"].append(cur.nickname)

        for player_id, prev in previous_by_id.items():
            if prev.level is None:
                continue
            cur = current_by_id.get(player_id)
            left_level = cur is None or cur.level != prev.level
            if not left_level:
                continue
            nickname = cur.nickname if cur else prev.nickname
            if query and query not in (nickname or "").lower():
                continue
            levels.setdefault(int(prev.level), {"count": 0, "up": [], "down": []})["down"].append(nickname)

    result = []
    for level_value in sorted(levels.keys(), reverse=True):
        item = levels[level_value]
        item["up"].sort(key=str.casefold)
        item["down"].sort(key=str.casefold)
        result.append({
            "level": level_value,
            "count": item["count"],
            "up": item["up"],
            "down": item["down"],
        })

    return jsonify(
        ready=True,
        levels=result,
        dates=[value.isoformat() for value in dates],
        date_from=previous_date.isoformat() if previous_date else date_to.isoformat(),
        date_to=date_to.isoformat(),
        previous_date=previous_date.isoformat() if previous_date else None,
    )


@app.get("/api/level-players")
def api_level_players():
    """Полные параметры игроков выбранного уровня, отсортированные по Силе."""
    dates = completed_snapshot_dates()
    if not dates:
        return jsonify(ready=False, players=[])
    level = request.args.get("level", type=int)
    if level is None:
        return jsonify(ready=False, players=[]), 400
    date_to = parse_date_for_api(request.args.get("to"), dates[0])
    query = request.args.get("q", "").strip()

    rows = PlayerSnapshot.query.filter(
        PlayerSnapshot.batch_at == date_to,
        PlayerSnapshot.level == level,
    )
    if query:
        rows = rows.filter(PlayerSnapshot.nickname.ilike(f"%{query}%"))
    rows = rows.order_by(PlayerSnapshot.power.desc().nullslast(), PlayerSnapshot.nickname.asc()).all()

    return jsonify(
        ready=True,
        level=level,
        players=[{
            "id": p.player_id,
            "nickname": p.nickname,
            "level": p.level,
            "power": p.power,
            "defense": p.defense,
            "agility": p.agility,
            "mastery": p.mastery,
            "vitality": p.vitality,
            "profile_url": f"https://playwekings.mobi/hero/detail?player={p.player_id}",
        } for p in rows],
    )
# Готовые результаты "Жизнь WEKINGS" держим в памяти до следующего снимка.
# Поэтому посетители не заставляют сервер повторно пересчитывать тысячи игроков.
_life_cache = {}
_life_cache_lock = threading.Lock()

def _life_cache_version():
    state = db.session.get(ScanState, 1)
    return state.finished_at.isoformat() if state and state.finished_at else "none"

def _life_cache_get(key):
    version = _life_cache_version()
    with _life_cache_lock:
        item = _life_cache.get(key)
        return item["data"] if item and item["version"] == version else None

def _life_cache_put(key, data):
    with _life_cache_lock:
        _life_cache[key] = {"version": _life_cache_version(), "data": data}
    return data

LIFE_METRICS = [
    ("power", "Сила", "⚡"), ("stat_sum", "Сумма характеристик", "💪"),
    ("glory", "Слава", "🏆"), ("bandit_wins", "Победы над наемниками", "⚔️"),
    ("dragon_wins", "Победы над Драконом", "🐉"), ("serpent_wins", "Победы над Змеем", "🐍"),
    ("silver_stolen", "Награблено серебра", "💰"), ("crystals_stolen", "Награблено кристаллов", "💎"),
    ("mine", "Шахта", "⛏️"), ("crusade", "Походы", "🛡️"), ("quests", "Задания", "📜"),
    ("goblins", "Гоблины", "👺"), ("lord_wins", "Победы над Владыкой", "👑"),
    ("undead_wins", "Победы над нежитью", "☠️"), ("fishing", "Рыбалка", "🎣"),
]

def _life_snapshot_dates():
    """Вернуть даты готовых снимков без DISTINCT по огромной player_snapshot."""
    state = db.session.get(ScanState, 1)
    try:
        query = db.session.query(SnapshotBatch.batch_at)
        if state and state.finished_at:
            query = query.filter(SnapshotBatch.batch_at <= state.finished_at)
        rows = query.order_by(SnapshotBatch.batch_at.desc()).limit(300).all()
        if rows:
            return [row.batch_at for row in rows]
    except Exception:
        db.session.rollback()

    # Временно для старой БД до создания/backfill SnapshotBatch.
    query = db.session.query(PlayerSnapshot.batch_at).distinct()
    if state and state.finished_at:
        query = query.filter(PlayerSnapshot.batch_at <= state.finished_at)
    return [row.batch_at for row in query.order_by(PlayerSnapshot.batch_at.desc()).limit(300).all()]


def _ensure_daily_top_cache_table():
    # Создаём только одну маленькую таблицу лениво из фонового сканирования.
    # Это не замедляет запуск Gunicorn.
    DailyTopCache.__table__.create(db.engine, checkfirst=True)


def _daily_top_load(kind, report_date):
    kind = f"active_{kind}"
    try:
        row = DailyTopCache.query.filter_by(kind=kind, report_date=report_date).first()
        if not row:
            return None
        return json.loads(row.payload)
    except Exception:
        db.session.rollback()
        return None


def _daily_top_save(kind, report_date, payload):
    kind = f"active_{kind}"
    _ensure_daily_top_cache_table()
    now = datetime.now(timezone.utc)
    row = DailyTopCache.query.filter_by(kind=kind, report_date=report_date).first()
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if row is None:
        row = DailyTopCache(
            report_date=report_date, kind=kind, payload=encoded,
            created_at=now, updated_at=now,
        )
        db.session.add(row)
    else:
        row.payload = encoded
        row.updated_at = now
    db.session.commit()
    return payload


def _record_snapshot_batch(batch_at):
    """Зарегистрировать готовый batch в маленькой таблице-справочнике."""
    if not batch_at:
        return
    try:
        if db.session.get(SnapshotBatch, batch_at) is None:
            db.session.add(SnapshotBatch(
                batch_at=batch_at,
                created_at=datetime.now(timezone.utc),
            ))
            db.session.commit()
    except Exception:
        db.session.rollback()
        app.logger.exception("Snapshot batch registry update failed")


def _backfill_snapshot_batches():
    """Однократно заполнить справочник дат из старой player_snapshot."""
    try:
        db.create_all()
        dialect = db.engine.dialect.name
        if dialect == "postgresql":
            db.session.execute(db.text("""
                INSERT INTO snapshot_batch (batch_at, created_at)
                SELECT batch_at, MIN(batch_at)
                FROM player_snapshot
                GROUP BY batch_at
                ON CONFLICT (batch_at) DO NOTHING
            """))
        elif dialect == "sqlite":
            db.session.execute(db.text("""
                INSERT OR IGNORE INTO snapshot_batch (batch_at, created_at)
                SELECT batch_at, MIN(batch_at)
                FROM player_snapshot
                GROUP BY batch_at
            """))
        db.session.commit()
        app.logger.info("Snapshot batch registry backfilled")
    except Exception:
        db.session.rollback()
        app.logger.exception("Snapshot batch backfill failed")


def _cleanup_old_snapshots(force=False):
    """Удаляет лишние исторические снимки, не трогая текущую историю.

    Правило хранения:
      * последние SNAPSHOT_KEEP_ALL_DAYS дней — все снимки;
      * следующие дни до SNAPSHOT_KEEP_DAILY_DAYS — только последний снимок
        каждого календарного дня по игровому времени (МСК);
      * старше SNAPSHOT_KEEP_DAILY_DAYS — удалить полностью.

    Очистка идёт небольшими транзакциями, поэтому обычная работа сайта не
    блокируется одной огромной DELETE-транзакцией. Обычный VACUUM после неё
    позволяет PostgreSQL повторно использовать освобождённые страницы.
    """
    global _snapshot_cleanup_last_run
    now_monotonic = time.monotonic()
    with _snapshot_cleanup_lock:
        if not force and now_monotonic - _snapshot_cleanup_last_run < 20 * 3600:
            return {"skipped": True}
        _snapshot_cleanup_last_run = now_monotonic

    if not db.engine.dialect.name in {"postgresql", "sqlite"}:
        return {"skipped": True, "reason": "unsupported database"}

    now = datetime.now(timezone.utc)
    all_cutoff = now - timedelta(days=SNAPSHOT_KEEP_ALL_DAYS)
    daily_cutoff = now - timedelta(days=SNAPSHOT_KEEP_DAILY_DAYS)

    deleted_batches = 0
    deleted_events = 0
    try:
        # Registry is tiny compared with player_snapshot. Only an empty registry
        # needs the one-time backfill; never GROUP BY the multi-GB snapshot table
        # during every scheduled cleanup.
        if db.session.query(SnapshotBatch.batch_at).first() is None:
            _backfill_snapshot_batches()

        rows = (
            db.session.query(SnapshotBatch.batch_at)
            .filter(SnapshotBatch.batch_at < all_cutoff)
            .order_by(SnapshotBatch.batch_at.desc())
            .all()
        )
        app.logger.info(
            "Snapshot cleanup plan: %s batches older than %s; retention=%s/%s days",
            len(rows), all_cutoff.isoformat(), SNAPSHOT_KEEP_ALL_DAYS, SNAPSHOT_KEEP_DAILY_DAYS,
        )
        daily_keep = {}
        for row in rows:
            batch = row.batch_at
            if batch is None:
                continue
            if batch >= daily_cutoff:
                day = game_date(batch)
                if day not in daily_keep:
                    daily_keep[day] = batch

        keep_batches = set(daily_keep.values())
        obsolete = [row.batch_at for row in rows if row.batch_at not in keep_batches]

        # Удаляем старые снимки пакетами. Сами batch_at сначала берём из
        # маленького реестра, поэтому здесь нет GROUP BY по 4+ GB таблице.
        for start in range(0, len(obsolete), SNAPSHOT_CLEANUP_BATCHES_PER_COMMIT):
            chunk = obsolete[start:start + SNAPSHOT_CLEANUP_BATCHES_PER_COMMIT]
            db.session.query(PlayerSnapshot).filter(
                PlayerSnapshot.batch_at.in_(chunk)
            ).delete(synchronize_session=False)
            db.session.query(SnapshotBatch).filter(
                SnapshotBatch.batch_at.in_(chunk)
            ).delete(synchronize_session=False)
            db.session.commit()
            db.session.expire_all()
            deleted_batches += len(chunk)

        # События участка тоже не должны расти бесконечно. Их исторический
        # отчёт нужен только на разумном горизонте.
        event_cutoff = now - timedelta(days=SNAPSHOT_KEEP_DAILY_DAYS)
        result = db.session.execute(
            db.text("DELETE FROM garden_event WHERE event_at < :cutoff"),
            {"cutoff": event_cutoff},
        )
        deleted_events = result.rowcount if result.rowcount is not None else 0
        arena_result = db.session.execute(
            db.text("DELETE FROM arena_event WHERE event_at < :cutoff"),
            {"cutoff": event_cutoff},
        )
        deleted_arena_events = arena_result.rowcount if arena_result.rowcount is not None else 0
        db.session.commit()

        app.logger.info(
            "Snapshot cleanup: removed %s old batches, %s garden events and %s arena events; kept all %s days, daily to %s days",
            deleted_batches, deleted_events, deleted_arena_events, SNAPSHOT_KEEP_ALL_DAYS, SNAPSHOT_KEEP_DAILY_DAYS,
        )

        # VACUUM обычный (не VACUUM FULL): безопасен для работающего сайта и
        # освобождённые страницы PostgreSQL сможет использовать повторно.
        if db.engine.dialect.name == "postgresql" and deleted_batches:
            try:
                with db.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                    conn.execute(db.text("VACUUM (ANALYZE) player_snapshot"))
                    conn.execute(db.text("VACUUM (ANALYZE) garden_event"))
            except Exception:
                app.logger.exception("PostgreSQL VACUUM after snapshot cleanup failed")

        return {
            "deleted_batches": deleted_batches,
            "deleted_events": deleted_events,
            "kept_all_days": SNAPSHOT_KEEP_ALL_DAYS,
            "kept_daily_days": SNAPSHOT_KEEP_DAILY_DAYS,
        }
    except Exception:
        db.session.rollback()
        app.logger.exception("Snapshot cleanup failed")
        return {"error": True}


def _calculate_daily_top_payload(report_date, kind):
    dates = _life_snapshot_dates()
    day_dates = sorted(dt for dt in dates if game_date(dt) == report_date)
    if len(day_dates) < 2:
        return {"ready": False, "tops": [], "date": report_date.isoformat()}
    before_at, current_at = day_dates[0], day_dates[-1]
    tops, hero = _build_delta_tops(before_at, current_at)
    return {
        "ready": True, "date": report_date.isoformat(),
        "from_date": before_at.isoformat(), "to_date": current_at.isoformat(),
        "tops": tops, "hero": hero,
    }


def _warm_daily_top_cache_after_scan():
    """Считает топы после снимка и сохраняет результат в БД.
    После этого пользовательские клики не выполняют тяжёлый SQL/расчёт.
    Вчерашний результат после закрытия дня больше не пересчитываем.
    """
    _ensure_daily_top_cache_table()
    today = game_date(datetime.now(timezone.utc))
    yesterday = today - timedelta(days=1)

    # Сегодня может измениться после каждого нового снимка — обновляем готовый результат.
    today_payload = _calculate_daily_top_payload(today, "today")
    _daily_top_save("today", today, today_payload)

    # Вчерашний день закрыт: если результат уже записан, больше его не считаем.
    existing = _daily_top_load("yesterday", yesterday)
    if existing is None:
        yesterday_payload = _calculate_daily_top_payload(yesterday, "yesterday")
        if yesterday_payload.get("ready"):
            _daily_top_save("yesterday", yesterday, yesterday_payload)


@app.get("/api/life")
def api_life():
    period = request.args.get("period", "now")
    cache_key = f"life:{period}"
    cached = _life_cache_get(cache_key)
    if cached is not None:
        return jsonify(cached)
    dates = _life_snapshot_dates()
    if len(dates) < 2:
        return jsonify(ready=False, events=[], heroes=[], period=period)
    latest = dates[0]
    if period == "today":
        same_day = [d for d in dates if game_date(d) == game_date(latest)]
        previous = same_day[-1] if len(same_day) > 1 else dates[1]
    elif period == "7d":
        target = _as_utc(latest) - timedelta(days=7)
        older = [d for d in dates[1:] if _as_utc(d) <= target]
        previous = older[0] if older else dates[-1]
    else:
        previous = dates[1]

    active_ids = _ranking_ids(latest)
    current_rows = PlayerSnapshot.query.filter_by(batch_at=latest).filter(PlayerSnapshot.player_id.in_(active_ids)).all()
    before = {p.player_id: p for p in PlayerSnapshot.query.filter_by(batch_at=previous).filter(PlayerSnapshot.player_id.in_(active_ids)).all()}
    events, heroes = [], []

    for p in current_rows:
        old = before.get(p.player_id)
        if not old: continue
        if p.brotherhood != old.brotherhood:
            if p.brotherhood and not old.brotherhood: text=f"вступил в братство «{p.brotherhood}»"
            elif old.brotherhood and not p.brotherhood: text=f"покинул братство «{old.brotherhood}»"
            else: text=f"перешёл из «{old.brotherhood}» в «{p.brotherhood}»"
            events.append({"kind":"brotherhood","icon":"🛡️","player_id":p.player_id,"nickname":p.nickname,"text":text,"score":9*10**14})
        if p.clan != old.clan:
            if p.clan and not old.clan: text=f"вступил в клан «{p.clan}»"
            elif old.clan and not p.clan: text=f"покинул клан «{old.clan}»"
            else: text=f"сменил клан «{old.clan}» → «{p.clan}»"
            events.append({"kind":"clan","icon":"♜","player_id":p.player_id,"nickname":p.nickname,"text":text,"score":8*10**14})

    for key,label,icon in LIFE_METRICS:
        changes=[]
        for p in current_rows:
            old=before.get(p.player_id)
            if not old: continue
            a=getattr(p,key,None); b=getattr(old,key,None)
            if a is None or b is None: continue
            delta=int(a)-int(b)
            if delta>0: changes.append((delta,p))
        changes.sort(key=lambda x:x[0], reverse=True)
        if changes:
            delta,p=changes[0]
            heroes.append({"metric":key,"label":label,"icon":icon,"player_id":p.player_id,"nickname":p.nickname,"gain":delta})
            for delta,p in changes[:3]:
                events.append({"kind":key,"icon":icon,"player_id":p.player_id,"nickname":p.nickname,
                               "text":f"{label}: +{delta:,}".replace(","," "),"score":delta})

            # Life feed: organization membership changes are intentionally hidden.
            # We keep their calculation intact and only exclude them from the response,
            # so the Life API remains stable.
            events = [e for e in events if e.get("kind") not in {"clan", "brotherhood"}]

    events.sort(key=lambda e:e["score"], reverse=True)
    compact=[]; seen=set()
    for event in events:
        k=(event["kind"],event["player_id"],event["text"])
        if k in seen: continue
        seen.add(k); event.pop("score",None); compact.append(event)
        if len(compact)>=40: break
    heroes.sort(key=lambda h:h["gain"], reverse=True)
    payload = dict(ready=True, period=period, from_date=previous.isoformat(), to_date=latest.isoformat(),
                   events=compact, heroes=heroes[:8])
    _life_cache_put(cache_key, payload)
    return jsonify(payload)



YESTERDAY_TOP_METRICS = [
    # Все числовые накопительные показатели, которые сохраняются в дневных снимках.
    ("glory", "Слава", "🏆"),
    ("wins", "Победы", "🏅"),
    ("losses", "Поражения", "💥"),
    ("dragon_wins", "Победы над Драконом", "🐉"),
    ("serpent_wins", "Победы над Змеем", "🐍"),
    ("beasts_killed", "Убито зверей", "🐾"),
    ("silver_stolen", "Украдено серебра", "💰"),
    ("silver_lost", "Потеряно серебра", "🪙"),
    ("crystals_stolen", "Украдено кристаллов", "💎"),
    ("crystals_lost", "Потеряно кристаллов", "🔹"),
    ("bandit_wins", "Победы над наёмниками", "⚔️"),
    ("mine", "Шахта", "⛏️"),
    ("crusade", "Походы", "🛡️"),
    ("quests", "Задания", "📜"),
    ("pet_fights", "Бои питомцев", "🐺"),
    ("garden", "Участок", "🌱"),
    ("goblins", "Гоблины", "👺"),
    ("lord_wins", "Победы над Владыкой", "👑"),
    ("undead_wins", "Победы над нежитью", "☠️"),
    ("heroes_wins", "Победы над героями", "🗡️"),
    ("serpent_fights", "Бои со Змеем", "🌊"),
    ("sent_gifts", "Отправлено подарков", "🎁"),
    ("fishing", "Рыбалка", "🎣"),
    ("dragon_kills", "Убийства Дракона", "🔥"),
    ("serpent_kills", "Убийства Змея", "🌊"),
]

def _build_delta_tops(before_at, current_at):
    """Calculate tops from one SQL join instead of loading two ORM snapshots.

    The old implementation materialized ~8k PlayerSnapshot objects twice and then
    walked them once for every metric. That made the first click on Top Today/
    Yesterday expensive and could hold the only web worker busy for a long time.
    """
    current = aliased(PlayerSnapshot)
    previous = aliased(PlayerSnapshot)
    metrics = YESTERDAY_TOP_METRICS
    columns = [current.player_id, current.nickname]
    for key, _label, _icon in metrics:
        columns.extend([getattr(current, key), getattr(previous, key)])

    rows = (
        db.session.query(*columns)
        .join(
            previous,
            and_(
                previous.player_id == current.player_id,
                previous.batch_at == before_at,
            ),
        )
        .filter(current.batch_at == current_at, current.player_id.in_(_ranking_ids(current_at)))
        .all()
    )

    best = {key: None for key, _label, _icon in metrics}
    first_counts = {}
    first_total_gain = {}
    first_players = {}

    for row in rows:
        player_id = row[0]
        nickname = row[1]
        for i, (key, label, icon) in enumerate(metrics):
            current_value = row[2 + i * 2]
            previous_value = row[3 + i * 2]
            if current_value is None or previous_value is None:
                continue
            gain = int(current_value) - int(previous_value)
            if gain <= 0:
                continue
            old_best = best[key]
            if old_best is None or gain > old_best[0]:
                best[key] = (gain, player_id, nickname, label, icon)

    tops = []
    for key, label, icon in metrics:
        item = best[key]
        if not item:
            continue
        gain, player_id, nickname, label, icon = item
        tops.append({
            "metric": key,
            "label": label,
            "icon": icon,
            "player_id": player_id,
            "nickname": nickname,
            "gain": gain,
        })
        first_counts[player_id] = first_counts.get(player_id, 0) + 1
        first_total_gain[player_id] = first_total_gain.get(player_id, 0) + gain
        first_players[player_id] = nickname

    hero = None
    if first_counts:
        pid = max(first_counts, key=lambda x: (first_counts[x], first_total_gain[x]))
        hero = {
            "player_id": pid,
            "nickname": first_players[pid],
            "first_places": first_counts[pid],
        }
    return tops, hero


@app.get("/api/today-tops")
def api_today_tops():
    today = game_date(datetime.now(timezone.utc))
    # Сначала читаем постоянный результат из БД — без пересчёта игроков.
    cached_db = _daily_top_load("today", today)
    if cached_db is not None:
        return jsonify(cached_db)

    # Только если это новый день/новая БД и готового результата ещё нет.
    payload = _calculate_daily_top_payload(today, "today")
    try:
        _daily_top_save("today", today, payload)
    except Exception:
        db.session.rollback()
    return jsonify(payload)


@app.get("/api/yesterday-tops")
def api_yesterday_tops():
    yesterday = game_date(datetime.now(timezone.utc)) - timedelta(days=1)
    # Вчерашние топы постоянные: один раз рассчитали и дальше только SELECT из БД.
    cached_db = _daily_top_load("yesterday", yesterday)
    if cached_db is not None:
        return jsonify(cached_db)

    payload = _calculate_daily_top_payload(yesterday, "yesterday")
    try:
        _daily_top_save("yesterday", yesterday, payload)
    except Exception:
        db.session.rollback()
    return jsonify(payload)


@app.get("/api/life-summary")
def api_life_summary():
    cached = _life_cache_get("life:summary")
    if cached is not None:
        return jsonify(cached)
    dates = _life_snapshot_dates()
    if len(dates) < 2:
        return jsonify(ready=False)

    latest = dates[0]
    same_day = [d for d in dates if game_date(d) == game_date(latest)]
    day_start = same_day[-1] if len(same_day) > 1 else dates[1]

    active_ids = _ranking_ids(latest)
    current = PlayerSnapshot.query.filter_by(batch_at=latest).filter(PlayerSnapshot.player_id.in_(active_ids)).all()
    old_rows = PlayerSnapshot.query.filter_by(batch_at=day_start).filter(PlayerSnapshot.player_id.in_(active_ids)).all()
    old = {p.player_id: p for p in old_rows}

    levels = brotherhood_changes = clan_changes = 0
    total_power_gain = 0
    activity = []
    brotherhood_contributors = []
    clan_contributors = []

    for p in current:
        b = old.get(p.player_id)
        if not b:
            continue
        if p.level is not None and b.level is not None and p.level > b.level:
            levels += 1
        if p.brotherhood != b.brotherhood:
            brotherhood_changes += 1
        if p.clan != b.clan:
            clan_changes += 1

        power_gain = max(0, int(p.power or 0) - int(b.power or 0))
        stat_gain = max(0, int(p.stat_sum or 0) - int(b.stat_sum or 0))
        wins_gain = max(0, int(p.wins or 0) - int(b.wins or 0))
        bandit_gain = max(0, int(p.bandit_wins or 0) - int(b.bandit_wins or 0))
        dragon_gain = max(0, int(p.dragon_wins or 0) - int(b.dragon_wins or 0))
        serpent_gain = max(0, int(p.serpent_wins or 0) - int(b.serpent_wins or 0))
        quests_gain = max(0, int(p.quests or 0) - int(b.quests or 0))
        mine_gain = max(0, int(p.mine or 0) - int(b.mine or 0))
        total_power_gain += power_gain

        # TOP вкладов: прирост суммы характеристик игрока, зачисленный его
        # текущему братству/клану. Игрок должен состоять в этой организации
        # и в начале периода, чтобы переход между организациями не выглядел
        # как искусственный "вклад".
        if stat_gain > 0:
            if valid_group_name(p.brotherhood) and p.brotherhood == b.brotherhood:
                brotherhood_contributors.append({
                    "player_id": p.player_id, "nickname": p.nickname,
                    "organization": p.brotherhood.strip(), "gain": stat_gain,
                })
            if valid_group_name(p.clan) and p.clan == b.clan:
                clan_contributors.append({
                    "player_id": p.player_id, "nickname": p.nickname,
                    "organization": p.clan.strip(), "gain": stat_gain,
                })

        # Weighted only to select an interesting "hero", not a game score.
        score = (power_gain + stat_gain * 5 + wins_gain * 5000 +
                 bandit_gain * 10000 + dragon_gain * 100000 +
                 serpent_gain * 100000 + quests_gain * 1000 + mine_gain * 1000)
        if score > 0:
            activity.append({
                "player_id": p.player_id, "nickname": p.nickname, "score": score,
                "power_gain": power_gain, "stat_gain": stat_gain,
                "wins_gain": wins_gain, "bandit_gain": bandit_gain,
                "dragon_gain": dragon_gain, "serpent_gain": serpent_gain,
                "quests_gain": quests_gain, "mine_gain": mine_gain
            })

    activity.sort(key=lambda x: x["score"], reverse=True)
    brotherhood_contributors.sort(key=lambda x: (-x["gain"], x["nickname"].lower()))
    clan_contributors.sort(key=lambda x: (-x["gain"], x["nickname"].lower()))
    hero = activity[0] if activity else None

    payload = dict(
        ready=True,
        from_date=day_start.isoformat(), to_date=latest.isoformat(),
        summary={
            "levels": levels,
            "brotherhood_changes": brotherhood_changes,
            "clan_changes": clan_changes,
            "total_power_gain": total_power_gain,
            "active_players": len(activity),
        },
        hero=hero,
        top_active=activity[:5],
        top_brotherhood=brotherhood_contributors[:5],
        top_clan=clan_contributors[:5],
    )
    _life_cache_put("life:summary", payload)
    return jsonify(payload)

_snapshot_dates_cache = {"at": 0.0, "finished_at": None, "dates": None}

def completed_snapshot_dates():
    # Главная страница одновременно запрашивает /api/status и /api/players.
    # Не заставляем PostgreSQL дважды пересчитывать список снимков.
    scan_state = db.session.get(ScanState, 1)
    finished_at = scan_state.finished_at if scan_state else None
    now = time.monotonic()
    cached = _snapshot_dates_cache
    if (
        cached["dates"] is not None
        and cached["finished_at"] == finished_at
        and now - cached["at"] < 300
    ):
        return list(cached["dates"])
    try:
        query = db.session.query(SnapshotBatch.batch_at)
        if scan_state and scan_state.finished_at:
            query = query.filter(SnapshotBatch.batch_at <= scan_state.finished_at)
        candidates = [row.batch_at for row in query.order_by(SnapshotBatch.batch_at.desc()).limit(1000).all()]
    except Exception:
        db.session.rollback()
        # Совместимость на время миграции старой БД. После backfill этот путь
        # больше не используется и тяжёлый DISTINCT исчезает из обычных запросов.
        query = db.session.query(PlayerSnapshot.batch_at).distinct()
        if scan_state and scan_state.finished_at:
            query = query.filter(PlayerSnapshot.batch_at <= scan_state.finished_at)
        candidates = [row.batch_at for row in query.order_by(PlayerSnapshot.batch_at.desc()).limit(1000).all()]

    trusted = []
    seen_days = set()
    for value in candidates:
        day = game_date(value)
        if day in seen_days:
            continue
        seen_days.add(day)
        trusted.append(value)
    cached["at"] = now
    cached["finished_at"] = finished_at
    cached["dates"] = tuple(trusted)
    return trusted


def valid_group_name(value):
    if not value:
        return False
    normalized = value.strip().lower().replace("ё", "е")
    if not normalized or normalized in {"—", "-", "нет", "none"}:
        return False
    return not any(
        phrase in normalized
        for phrase in (
            "не состоит в клане",
            "не состоит в братстве",
            "не состоит",
        )
    )


@app.get("/api/luck/brotherhoods")
def api_luck_brotherhoods():
    names = set()
    for row in Player.query.with_entities(Player.brotherhood).distinct().yield_per(250):
        name = (row[0] or "").strip()
        if valid_group_name(name):
            names.add(name)
    return jsonify(brotherhoods=sorted(names, key=str.lower))


@app.get("/api/luck/members")
def api_luck_members():
    brotherhood = (request.args.get("brotherhood") or "").strip()
    if not brotherhood:
        return jsonify(error="Не указано братство"), 400
    players = (Player.query
        .with_entities(Player.id, Player.nickname, Player.level, Player.power, Player.brotherhood)
        .filter(Player.brotherhood.isnot(None))
        .filter(Player.brotherhood == brotherhood)
        .all())
    players = [p for p in players if valid_group_name(p.brotherhood)]
    players.sort(key=lambda p: (-int(p.level or 0), -int(p.power or 0), p.nickname.lower()))
    if len(players) > 35:
        players = sorted(players, key=lambda p: (-int(p.power or 0), p.nickname.lower()))[:35]
        players.sort(key=lambda p: (-int(p.level or 0), -int(p.power or 0), p.nickname.lower()))
    return jsonify(
        brotherhood=brotherhood,
        players=[{
            "id": p.id,
            "nickname": p.nickname,
            "level": int(p.level or 0),
            "power": int(p.power or 0),
        } for p in players],
    )


@app.route("/api/luck", methods=["GET", "POST"])
def api_luck():
    """Рассчитать удачу для выбранных получателей.

    Правила: каждый участник может дать максимум 3 удачи в день, одному
    получателю — максимум 1; получить выбранный игрок может не больше
    указанного пользователем количества (5, 7 или 9); себе нельзя.
    Отдающие сначала сортируются по уровню (30+ имеют приоритет), затем внутри
    каждой группы по убыванию силы или суммы статов. Получатели идут строго в порядке
    постановки галочек.
    """
    if request.method == "POST":
        payload = request.get_json(silent=True) or {}
        brotherhood = (payload.get("brotherhood") or "").strip()
        requested_raw = payload.get("requests") or []
        potion_raw = payload.get("potion_users") or []
    else:
        brotherhood = (request.args.get("brotherhood") or "").strip()
        requested_raw = []
        potion_raw = []

    if not brotherhood:
        return jsonify(error="Не указано братство"), 400

    players = (Player.query
        .with_entities(Player.id, Player.nickname, Player.level, Player.power, Player.brotherhood,
                       Player.defense, Player.agility, Player.mastery)
        .filter(Player.brotherhood.isnot(None))
        .filter(Player.brotherhood == brotherhood)
        .all())
    players = [p for p in players if valid_group_name(p.brotherhood)]
    players.sort(key=lambda p: (-(1 if int(p.level or 0) >= 30 else 0), -int(p.power or 0), p.nickname.lower()))

    if len(players) < 2:
        return jsonify(error="В братстве должно быть минимум 2 игрока"), 400
    if len(players) > 35:
        players = players[:35]

    player_by_id = {p.id: p for p in players}
    selected = {}
    if requested_raw:
        for item in requested_raw:
            try:
                pid = int(item.get("id"))
                amount = int(item.get("amount"))
            except (TypeError, ValueError, AttributeError):
                continue
            if pid in player_by_id and amount in (5, 7, 9):
                selected[pid] = amount
    else:
        # GET оставляем для совместимости: если старый URL вызывается напрямую,
        # рассчитываем всем участникам по 7, как раньше.
        selected = {p.id: 7 for p in players}

    if not selected:
        return jsonify(error="Выберите хотя бы одного получателя и укажите количество удачи"), 400

    # Игроки, выпившие Зелье Обновления Пожеланий, могут отдать до 6 удач.
    potion_users = set()
    for item in potion_raw:
        try:
            pid = int(item)
        except (TypeError, ValueError):
            continue
        if pid in player_by_id:
            potion_users.add(pid)

    # Порядок получателей = порядок, в котором пользователь ставил галочки.
    # Первый выбранный получает удачу первым,
    # затем распределение переходит ко второму выбранному и т.д.
    if requested_raw:
        ordered_ids = []
        for item in requested_raw:
            try:
                pid = int(item.get("id"))
            except (TypeError, ValueError, AttributeError):
                continue
            if pid in selected and pid not in ordered_ids:
                ordered_ids.append(pid)
        receivers = [player_by_id[pid] for pid in ordered_ids]
    else:
        receivers = [player_by_id[pid] for pid in selected]
    received = {p.id: 0 for p in receivers}
    used_pairs = set()
    assignments = []

    # Меняем только очередь отдающих после определения состава и получателей.
    priority = payload.get("priority", "power") if request.method == "POST" else "power"
    if priority not in ("power", "stats"):
        return jsonify(error="Неизвестный способ раздачи"), 400
    if priority == "stats":
        # При равенстве суммы сохраняем исходный порядок по силе и имени.
        players.sort(key=lambda p: (
            int(p.level or 0) >= 30,
            sum(int(v or 0) for v in (p.power, p.defense, p.agility, p.mastery)),
        ), reverse=True)

    # Сначала раздают игроки с более высоким приоритетом. Обычный лимит — 3 удачи,
    # с Зельем Обновления Пожеланий — 6 удач. Одному получателю — не более одной.
    away_raw = payload.get("away", []) if request.method == "POST" else []
    if not isinstance(away_raw, list):
        return jsonify(error="Неверный список игроков в запое"), 400
    away = {pid for pid in away_raw if type(pid) is int and pid in player_by_id}
    givers = [p for p in players if p.id not in away]
    for giver in givers:
        giver_limit = 6 if giver.id in potion_users else 3
        for _ in range(giver_limit):
            candidate = next((r for r in receivers
                if r.id != giver.id
                and received[r.id] < selected[r.id]
                and (giver.id, r.id) not in used_pairs), None)
            if candidate is None:
                break
            used_pairs.add((giver.id, candidate.id))
            received[candidate.id] += 1
            assignments.append({
                "giver_id": giver.id,
                "giver": giver.nickname,
                "receiver_id": candidate.id,
                "receiver": candidate.nickname,
            })

    by_receiver = {}
    for item in assignments:
        by_receiver.setdefault(item["receiver_id"], []).append(item)
    result = []
    for receiver in receivers:
        items = by_receiver.get(receiver.id, [])
        result.append({
            "receiver_id": receiver.id,
            "receiver": receiver.nickname,
            "level": int(receiver.level or 0),
            "power": int(receiver.power or 0),
            "requested": selected[receiver.id],
            "received": len(items),
            "givers": [{"id": x["giver_id"], "nickname": x["giver"]} for x in items],
        })

    requested_total = sum(selected.values())
    total_capacity = sum(6 if giver.id in potion_users else 3 for giver in givers)
    return jsonify(
        brotherhood=brotherhood,
        players=len(players),
        selected=len(selected),
        requested=requested_total,
        total=len(assignments),
        capacity=total_capacity,
        results=result,
    )


@app.get("/api/organizations")
def api_organizations():
    organization_type = request.args.get("type", "clan")
    if organization_type not in {"clan", "brotherhood"}:
        return jsonify(error="Неизвестный тип рейтинга"), 400

    page = max(1, request.args.get("page", 1, type=int))
    per_page = min(100, max(10, request.args.get("per_page", 50, type=int)))
    dates = completed_snapshot_dates()
    if len(dates) < 2:
        return jsonify(
            organizations=[],
            page=1,
            pages=1,
            total=0,
            dates=[value.isoformat() for value in dates],
            ready=False,
        )

    def parse_date(value, fallback):
        if not value:
            return fallback
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed if parsed in dates else fallback
        except ValueError:
            return fallback

    date_to = parse_date(request.args.get("to"), dates[0])
    date_to_index = dates.index(date_to)
    date_from = dates[min(date_to_index + 1, len(dates) - 1)]
    group_column = (
        PlayerSnapshot.clan
        if organization_type == "clan"
        else PlayerSnapshot.brotherhood
    )
    rows = (
        db.session.query(
            PlayerSnapshot.player_id,
            PlayerSnapshot.nickname,
            PlayerSnapshot.level,
            PlayerSnapshot.stat_sum,
            PlayerSnapshot.power,
            PlayerSnapshot.defense,
            PlayerSnapshot.agility,
            PlayerSnapshot.mastery,
            PlayerSnapshot.vitality,
            group_column.label("group_name"),
            PlayerSnapshot.batch_at,
        )
        .filter(PlayerSnapshot.batch_at.in_([date_from, date_to]))
        .all()
    )

    # Для раскрытого братства показываем вклад каждого игрока за выбранный
    # период. Для новых участников считаем их текущие статы вкладом, потому
    # что именно они добавили эту сумму в рейтинг организации.
    current_member_gains = {}

    current_groups = {}
    previous_groups = {}
    for row in rows:
        if not valid_group_name(row.group_name):
            continue
        name = row.group_name.strip()
        destination = current_groups if row.batch_at == date_to else previous_groups
        destination.setdefault(name, {})[row.player_id] = {
            "id": row.player_id,
            "nickname": row.nickname,
            "level": row.level,
            "stat_sum": row.stat_sum or 0,
            "power": row.power,
            "defense": row.defense,
            "agility": row.agility,
            "mastery": row.mastery,
            "vitality": row.vitality,
        }

    organizations = []
    for name, current_members in current_groups.items():
        previous_members = previous_groups.get(name, {})
        current_ids = set(current_members)
        previous_ids = set(previous_members)
        stat_sum = sum(member["stat_sum"] for member in current_members.values())
        previous_stat_sum = sum(member["stat_sum"] for member in previous_members.values())
        joined = [current_members[player_id] for player_id in current_ids - previous_ids]
        left = [previous_members[player_id] for player_id in previous_ids - current_ids]
        members = []
        for member in current_members.values():
            previous = previous_members.get(member["id"])
            gain = (int(member["stat_sum"] or 0) - int(previous["stat_sum"] or 0)) if previous else int(member["stat_sum"] or 0)
            item = dict(member)
            item["stat_gain"] = gain
            members.append(item)
        members.sort(key=lambda member: (-member["stat_sum"], member["nickname"].lower()))

        organizations.append(
            {
                "name": name,
                "member_count": len(current_members),
                "member_delta": len(current_members) - len(previous_members),
                "stat_sum": stat_sum,
                "stat_delta": stat_sum - previous_stat_sum,
                "members": members,
                "joined": sorted(joined, key=lambda member: member["nickname"].lower()),
                "left": sorted(left, key=lambda member: member["nickname"].lower()),
            }
        )

    # Небольшой ТОП-3 за неделю для каждого братства/клана. Берём начало недели
    # как ближайший доступный снимок не позже семи суток до выбранной даты.
    weekly_top_by_group = {}
    if organization_type in ("brotherhood", "clan"):
        weekly_target = _as_utc(date_to) - timedelta(days=7)
        weekly_from = next((d for d in dates[date_to_index + 1:] if _as_utc(d) <= weekly_target), dates[-1])
        if weekly_from != date_to:
            weekly_rows = (
                db.session.query(
                    PlayerSnapshot.player_id,
                    PlayerSnapshot.nickname,
                    PlayerSnapshot.stat_sum,
                    PlayerSnapshot.brotherhood,
                    PlayerSnapshot.clan,
                    PlayerSnapshot.batch_at,
                )
                .filter(PlayerSnapshot.batch_at.in_([weekly_from, date_to]))
                .all()
            )
            weekly_old = {}
            weekly_new = {}
            for row in weekly_rows:
                if not valid_group_name(row.brotherhood):
                    continue
                target = weekly_new if row.batch_at == date_to else weekly_old
                target[row.player_id] = row
            for player_id, current in weekly_new.items():
                group_value = current.brotherhood if organization_type == "brotherhood" else current.clan
                if not valid_group_name(group_value):
                    continue
                old_row = weekly_old.get(player_id)
                gain = int(current.stat_sum or 0) - int(old_row.stat_sum or 0) if old_row else int(current.stat_sum or 0)
                if gain <= 0:
                    continue
                group_name = group_value.strip()
                weekly_top_by_group.setdefault(group_name, []).append({
                    "player_id": player_id,
                    "nickname": current.nickname,
                    "gain": gain,
                })
            for group_name in weekly_top_by_group:
                weekly_top_by_group[group_name].sort(key=lambda x: (-x["gain"], x["nickname"].lower()))

    for group in organizations:
        group["weekly_top"] = weekly_top_by_group.get(group["name"], [])[:3]

    organizations.sort(key=lambda group: (-group["stat_sum"], group["name"].lower()))
    total = len(organizations)
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, pages)
    start = (page - 1) * per_page
    return jsonify(
        organizations=organizations[start : start + per_page],
        page=page,
        pages=pages,
        total=total,
        dates=[value.isoformat() for value in dates],
        date_from=date_from.isoformat(),
        date_to=date_to.isoformat(),
        ready=True,
        type=organization_type,
    )


@app.get("/api/status")
def api_status():
    try:
        state = db.session.get(ScanState, 1)
        # Не делаем COUNT(*) по всей таблице на каждом открытии сайта.
        # Количество игроков уже хранится в состоянии последнего сканирования.
        total_players = int(state.found_players or 0)
    except Exception:
        db.session.rollback()
        db.engine.dispose()
        state = db.session.get(ScanState, 1)
        total_players = int(state.found_players or 0)
    trusted_dates = completed_snapshot_dates()
    published_at = trusted_dates[0] if trusted_dates else state.finished_at
    return jsonify(
        running=state.running,
        current_player_id=state.current_player_id,
        max_player_id=state.max_player_id,
        found_players=state.found_players,
        started_at=state.started_at.isoformat() if state.started_at else None,
        finished_at=published_at.isoformat() if published_at else None,
        last_error=state.last_error,
        total_players=total_players,
    )


@app.post("/api/attacks/refresh")
def api_attacks_refresh():
    """Запускает только обновление прогноза Монаха в фоне.

    Доступно только администратору после входа через /wekings-login.
    Основная статистика игроков при этом не запускается и загрузку страницы
    не блокирует. Повторный ручной запрос ограничен двумя минутами.
    """
    if not _admin_allowed():
        return jsonify(ok=False, error="Требуется вход администратора"), 403

    global _last_attack_refresh_request

    now = datetime.now(timezone.utc)
    with _attack_refresh_lock:
        if (
            _last_attack_refresh_request is not None
            and now - _last_attack_refresh_request < timedelta(minutes=2)
        ):
            wait_seconds = max(1, int(120 - (now - _last_attack_refresh_request).total_seconds()))
            return jsonify(ok=False, busy=True, message=f"Подождите ещё {wait_seconds} сек."), 429

        if _attack_lock.locked():
            return jsonify(ok=False, busy=True, message="Прогноз уже обновляется."), 409

        _last_attack_refresh_request = now

    start_attack_thread()
    return jsonify(ok=True, started=True)


@app.get("/api/attacks")
def api_attacks():
    state = db.session.get(GameAttackState, 1)
    # Только отдаём сохранённое расписание.
    # Просмотр сайта НЕ запускает повторное сканирование Монаха.
    # Резерв: если парсер уже доказал прогноз в диагностике, но старое
    # значение weather_at по какой-либо причине не попало в БД, отдаём
    # распознанное значение напрямую через API. Это не влияет на Dragon/Serpent.
    # Диагностический результат относится к последнему фактическому запросу
    # Монаха и потому имеет приоритет над устаревшим значением в БД.
    # После перезапуска процесса debug очищается, и тогда используется БД.
    weather_value = _last_attack_debug.get("parsed") or (state.weather_at.isoformat() if state and state.weather_at else None)
    return jsonify(
        fetched_at=state.fetched_at.isoformat() if state and state.fetched_at else None,
        game_time=state.game_time.isoformat() if state and state.game_time else None,
        dragon_at=state.dragon_at.isoformat() if state and state.dragon_at else None,
        serpent_at=state.serpent_at.isoformat() if state and state.serpent_at else None,
        dragon_status=state.dragon_raw if state and not state.dragon_at else None,
        serpent_status=state.serpent_raw if state and not state.serpent_at else None,
        weather_at=weather_value,
        weather_status=state.weather_raw if state else None,
        error=state.last_error if state else None,
        debug=_last_attack_debug if _admin_allowed() else None,
    )


@app.get("/api/debug-wekings-player/<int:player_id>")
def api_debug_wekings_player(player_id):
    """Показывает исходные поля ForGlory API для одного игрока без записи в БД."""
    try:
        import scraper

        session = scraper._session(saved=True)
        try:
            response = session.get(scraper.API_URL, timeout=scraper.TIMEOUT, allow_redirects=True)
            if response.status_code in {401, 403} or "/login" in response.url:
                return jsonify(error="Нужна авторизация WEKINGS через /wekings-login"), 401
            response.raise_for_status()
            body = response.json()
            rows = body.get("data") if isinstance(body, dict) else body
            if not isinstance(rows, list):
                return jsonify(error="ForGlory API не вернул список data"), 502

            raw = next((row for row in rows if isinstance(row, dict) and scraper._int(row.get("id")) == player_id), None)
            if raw is None:
                return jsonify(error="Игрок не найден в ForGlory API", player_id=player_id), 404

            achievements = raw.get("achievements") if isinstance(raw.get("achievements"), dict) else {}
            normalized = scraper._normalize(raw)
            keys = [
                "beasts_killed", "pet_fights", "pet_kills",
                "wins", "losses", "dragon_wins", "serpent_wins",
                "bandit_wins", "mine", "crusade", "quests",
                "garden", "goblins", "sent_gifts", "fishing",
                "dragon_kills", "serpent_kills",
            ]
            return jsonify(
                player_id=player_id,
                nickname=raw.get("nickname") or raw.get("name"),
                raw_top_level={key: raw.get(key) for key in keys},
                raw_achievements={key: achievements.get(key) for key in keys},
                normalized={key: normalized.get(key) for key in keys},
                raw_keys=sorted(raw.keys()),
                achievement_keys=sorted(achievements.keys()),
            )
        finally:
            session.close()
    except Exception as exc:
        app.logger.exception("WEKINGS debug player failed: %r", exc)
        return jsonify(error=str(exc)), 500


@app.get("/api/player/by-name")
def api_player_by_name():
    """Exact profile lookup is independent of weekly ranking eligibility."""
    name = request.args.get("nickname", "").strip()
    if not name or len(name) > 160:
        return jsonify(error="Введите ник игрока"), 400
    match = Player.query.filter_by(nickname=name).order_by(Player.id).first()
    if match is None:
        if db.engine.dialect.name == "sqlite":
            # SQLite lower() only handles ASCII, including on Cyrillic names.
            match = next((row for row in db.session.query(Player.id, Player.nickname)
                          .order_by(Player.id) if row.nickname.casefold() == name.casefold()), None)
        else:
            match = Player.query.filter(
                db.func.lower(Player.nickname) == db.func.lower(name)
            ).order_by(Player.id).first()
    if match is None:
        return jsonify(error="Игрок не найден"), 404
    return api_player_detail(match.id)


@app.get("/api/player/<int:player_id>")
def api_player_detail(player_id):
    player = db.session.get(Player, player_id)
    if player is None:
        return jsonify(error="Игрок не найден"), 404

    fields = [
        "glory", "power", "defense", "agility", "mastery", "vitality",
        "stat_sum", "wins", "losses", "dragon_wins", "serpent_wins",
        "beasts_killed", "silver_stolen", "silver_lost",
        "crystals_stolen", "crystals_lost",
        "bandit_wins", "mine", "crusade", "quests", "pet_fights", "pet_kills",
        "garden", "goblins", "lord_wins", "undead_wins", "heroes_wins",
        "serpent_fights", "sent_gifts", "fishing", "dragon_kills", "serpent_kills",
    ]
    snapshots_query = PlayerSnapshot.query.filter_by(player_id=player_id)
    trusted_dates = completed_snapshot_dates()
    if trusted_dates:
        snapshots_query = snapshots_query.filter(
            PlayerSnapshot.batch_at.in_(trusted_dates)
        )
    snapshots = snapshots_query.order_by(PlayerSnapshot.batch_at.asc()).all()
    history = [
        {
            "date": snapshot.batch_at.isoformat(),
            **{field: getattr(snapshot, field) for field in fields},
        }
        for snapshot in snapshots
    ]
    if not history:
        history = [
            {
                "date": (player.scanned_at or datetime.utcnow()).isoformat(),
                **{
                    field: getattr(player, field, None)
                    for field in fields
                },
            }
        ]
    latest = snapshots[-1] if snapshots else player
    return jsonify(
        id=player.id,
        nickname=player.nickname,
        level=latest.level,
        clan=latest.clan,
        brotherhood=latest.brotherhood,
        last_activity=player.last_activity,
        profile_url=f"https://playwekings.mobi/hero/detail?player={player.id}",
        history=history,
    )


def run_scan():
    from scraper import scan_all_players

    with app.app_context():
        next_scan_delay = None
        state = db.session.get(ScanState, 1)
        if state.running:
            return
        state.running = True
        if state.current_player_id <= 1 or state.started_at is None:
            state.started_at = datetime.now(timezone.utc)
        state.last_error = None
        db.session.commit()
        batch_started_at = state.started_at
        try:
            existing_batch = (
                db.session.query(
                    db.func.count(PlayerSnapshot.id),
                    db.func.min(PlayerSnapshot.player_id),
                    db.func.max(PlayerSnapshot.player_id),
                )
                .filter(PlayerSnapshot.batch_at == batch_started_at)
                .one()
            )
            recent_rows = (
                db.session.query(
                    PlayerSnapshot.batch_at,
                    db.func.count(PlayerSnapshot.id).label("player_count"),
                )
                .filter(PlayerSnapshot.batch_at != batch_started_at)
                .group_by(PlayerSnapshot.batch_at)
                .order_by(PlayerSnapshot.batch_at.desc())
                .limit(7)
                .all()
            )
            recent_counts = sorted(
                row.player_count for row in recent_rows if row.player_count > 0
            )
            baseline = recent_counts[len(recent_counts) // 2] if recent_counts else 0
            existing_count, lowest_id, highest_id = existing_batch
            recovered_complete_batch = bool(
                baseline
                and existing_count >= int(baseline * 0.80)
                and lowest_id is not None and lowest_id <= 100
                and highest_id is not None
                and highest_id >= int(state.max_player_id * 0.90)
            )
            if recovered_complete_batch:
                completed_at = datetime.now(timezone.utc)
                PlayerSnapshot.query.filter_by(batch_at=batch_started_at).update(
                    {PlayerSnapshot.batch_at: completed_at},
                    synchronize_session=False,
                )
                state.current_player_id = 0
                state.found_players = existing_count
                state.finished_at = completed_at
                state.last_error = None
                db.session.commit()
                _record_snapshot_batch(completed_at)
                logger_message = (
                    "Recovered completed snapshot: %s players; "
                    "publishing without a redundant full rescan"
                )
                app.logger.info(logger_message, existing_count)
                return
            scan_all_players(
                db, Player, PlayerSnapshot, ScanState, LowLevelPlayer
            )
            state = db.session.get(ScanState, 1)
            batch_count = PlayerSnapshot.query.filter_by(
                batch_at=batch_started_at
            ).count()
            recent_previous_counts = (
                db.session.query(
                    PlayerSnapshot.batch_at,
                    db.func.count(PlayerSnapshot.id).label("player_count"),
                )
                .filter(PlayerSnapshot.batch_at != batch_started_at)
                .group_by(PlayerSnapshot.batch_at)
                .order_by(PlayerSnapshot.batch_at.desc())
                .limit(7)
                .all()
            )
            # Используем медиану последних отчётов. Старые снимки содержали
            # все ~29 тысяч ID, а новые — только активных игроков 5+ уровня
            # (~7920). Сравнение с историческим максимумом делало любой
            # нормальный новый отчёт «неполным» и запускало бесконечный повтор.
            recent_counts = sorted(
                row.player_count for row in recent_previous_counts
                if row.player_count > 0
            )
            baseline_count = (
                recent_counts[len(recent_counts) // 2] if recent_counts else 0
            )
            minimum_count = int(baseline_count * 0.80)
            if baseline_count and batch_count < minimum_count:
                # Не публикуем подозрительно маленький снимок. Оставляем тот
                # же batch_at и запускаем полный повтор с максимального ID.
                state.current_player_id = state.max_player_id
                state.last_error = (
                    f"Неполный снимок: найдено {batch_count} игроков, "
                    f"нужно не менее {minimum_count} относительно последних "
                    "отчётов. Сканирование повторится."
                )
                db.session.commit()
                raise RuntimeError(state.last_error)
            completed_at = datetime.now(timezone.utc)
            # Название готового отчёта определяется днём завершения полного
            # сбора, а не днём его запуска.
            PlayerSnapshot.query.filter_by(batch_at=batch_started_at).update(
                {PlayerSnapshot.batch_at: completed_at},
                synchronize_session=False,
            )
            state.finished_at = completed_at
            state.last_error = None
            db.session.commit()
            _record_snapshot_batch(completed_at)
            with _life_cache_lock:
                _life_cache.clear()
            # Сразу после готового часового снимка считаем "Жизнь" один раз
            # в фоновом потоке сканирования. Посетители затем получают готовый кэш.
            try:
                for _period in ("now", "today", "7d"):
                    with app.test_request_context(f"/api/life?period={_period}"):
                        api_life()
                with app.test_request_context("/api/life-summary"):
                    api_life_summary()
                # Топы считаются в фоне после готового снимка и сохраняются в БД.
                # Поэтому кнопки «Топы сегодня/вчера» выполняют только быстрый SELECT.
                _warm_daily_top_cache_after_scan()
                app.logger.info("Life WEKINGS + persistent today/yesterday tops warmed")
            except Exception:
                app.logger.exception("Life WEKINGS cache warm failed")
        except Exception as exc:
            db.session.rollback()
            app.logger.exception("Wekings scan failed")
            try:
                db.engine.dispose()
                state = db.session.get(ScanState, 1)
                state.last_error = str(exc)[:2000]
                db.session.commit()
            except Exception:
                db.session.rollback()
            # Не запускаем бесконечные повторы через 5 минут. Следующая
            # автоматическая попытка будет по штатному часовому расписанию.
            next_scan_delay = None
        finally:
            db.session.rollback()
            try:
                state = db.session.get(ScanState, 1)
                state.running = False
                db.session.commit()
            except Exception:
                db.session.rollback()
                db.engine.dispose()
            if next_scan_delay is not None:
                threading.Timer(next_scan_delay, start_scan_thread).start()


def start_scan_thread():
    threading.Thread(target=run_scan, daemon=True, name="wekings-scan").start()


def start_optional_db_maintenance():
    """Create performance indexes outside the Gunicorn import path."""
    if os.getenv("DB_MAINTENANCE_ON_BOOT", "false").lower() != "true":
        return

    def _worker():
        time.sleep(20)
        with app.app_context():
            try:
                # Новая таблица событий создаётся отдельно от основного старта Gunicorn.
                # Это не задерживает открытие сайта и безопасно для существующей БД.
                db.create_all()
                # Ничего нового тяжёлого не строим. Сначала безопасно удаляем
                # только индексы, которые являются точными дубликатами/остатками
                # старых версий приложения. Основные составные индексы и UNIQUE
                # constraint НЕ трогаем. Это уменьшает размер БД без потери данных.
                redundant_indexes = (
                    "ix_player_snapshot_player_id",
                    "ix_player_snapshot_batch_at",
                    "ix_player_snapshot_batch_at_desc",
                    "ix_snapshot_batch_level_power",
                    "ix_snapshot_batch_power",
                    "ix_snapshot_batch_glory",
                    "ix_snapshot_batch_defense",
                    "ix_snapshot_batch_agility",
                    "ix_snapshot_batch_mastery",
                    "ix_snapshot_batch_vitality",
                    "ix_snapshot_batch_stat_sum",
                )
                for index_name in redundant_indexes:
                    db.session.execute(db.text(
                        f'DROP INDEX IF EXISTS "{index_name}"'
                    ))
                db.session.commit()
                _backfill_snapshot_batches()
                _cleanup_old_snapshots(force=True)
                app.logger.info("Optional database performance indexes and retention checked")
            except Exception:
                db.session.rollback()
                app.logger.exception("Optional database maintenance failed")

    threading.Thread(target=_worker, daemon=True, name="db-maintenance").start()



def _run_snapshot_cleanup_background():
    with app.app_context():
        try:
            _cleanup_old_snapshots()
        finally:
            db.session.rollback()


def _drop_redundant_snapshot_indexes():
    """Удалить только безопасно известные избыточные индексы.

    Важно: функция НЕ удаляет UNIQUE-индекс (player_id, batch_at) и НЕ
    удаляет составной (batch_at, player_id). Она также не делает REINDEX/VACUUM
    FULL, чтобы не требовать дополнительного дискового места.
    """
    if db.engine.dialect.name != "postgresql":
        return
    redundant_indexes = (
        "ix_player_snapshot_player_id",
        "ix_player_snapshot_batch_at",
        "ix_player_snapshot_batch_at_desc",
        "ix_snapshot_batch_level_power",
        "ix_snapshot_batch_power",
        "ix_snapshot_batch_glory",
        "ix_snapshot_batch_defense",
        "ix_snapshot_batch_agility",
        "ix_snapshot_batch_mastery",
        "ix_snapshot_batch_vitality",
        "ix_snapshot_batch_stat_sum",
    )
    for index_name in redundant_indexes:
        db.session.execute(db.text(f'DROP INDEX IF EXISTS "{index_name}"'))
    db.session.commit()


def start_event_db_init():
    """Создаёт отсутствующие таблицы и запускает фоновую очистку истории.

    Важно: backfill реестра снимков выполняется только один раз — если
    SnapshotBatch пуст. Иначе каждый deploy делал бы GROUP BY по огромной
    player_snapshot и сам становился причиной медленного старта.
    """
    def _worker():
        time.sleep(20)
        with app.app_context():
            try:
                db.create_all()
                _drop_redundant_snapshot_indexes()
                if db.session.query(SnapshotBatch.batch_at).first() is None:
                    _backfill_snapshot_batches()
                _cleanup_old_snapshots(force=True)
                app.logger.info("GardenEvent, snapshot batch registry and retention checked")
            except Exception:
                db.session.rollback()
                app.logger.exception("Garden events/snapshot maintenance failed")
    threading.Thread(target=_worker, daemon=True, name="garden-events-db-init").start()


_attack_lock = threading.Lock()
_attack_refresh_lock = threading.Lock()
_last_attack_refresh_request = None


def request_attack_refresh_if_needed(state):
    """Обновляем расписание только один раз в сутки.

    Время Дракона/Змея приходит один раз в день. После сохранения в БД
    его нельзя перезапрашивать из-за того, что таймер события истёк:
    иначе страница может получить пустой ответ и стереть уже известное время.
    Новое расписание получаем только в новый календарный день или если
    расписание ещё ни разу не было сохранено.
    """
    global _last_attack_refresh_request

    now = datetime.now(timezone.utc)
    tz = ZoneInfo("Europe/Chisinau")
    today = now.astimezone(tz).date()
    fetched_at = _as_utc(state.fetched_at) if state and state.fetched_at else None

    if fetched_at and fetched_at.astimezone(tz).date() == today and state and state.dragon_at and state.serpent_at:
        return

    # Если сегодня уже была попытка, не создаём несколько параллельных запросов.
    with _attack_refresh_lock:
        if (
            _last_attack_refresh_request is not None
            and now - _last_attack_refresh_request < timedelta(minutes=5)
        ):
            return
        _last_attack_refresh_request = now
    start_attack_thread()


def update_attack_schedule():
    global _last_attack_debug
    if not _attack_lock.acquire(blocking=False):
        return
    try:
        from scraper import fetch_attack_schedule

        with app.app_context():
            state = db.session.get(GameAttackState, 1)
            try:
                result = fetch_attack_schedule()
                _last_attack_debug = result.get("weather_debug") or {}
                # Время Дракона и Змея приходит раз в сутки. Если парсер
                # в этот раз не распознал одно из двух значений, никогда не
                # затираем уже сохранённое время пустым результатом.
                for field in ("fetched_at", "game_time"):
                    if result.get(field) is not None:
                        setattr(state, field, result.get(field))
                for field in ("dragon_at", "serpent_at", "dragon_raw", "serpent_raw"):
                    value = result.get(field)
                    if value is not None:
                        setattr(state, field, value)

                # Не затираем последний корректный прогноз плавания пустым
                # результатом. Если Монах отдал прогноз, он сохраняется в БД;
                # если следующий запрос временно не увидел строку прогноза,
                # оставляем предыдущий валидный weather_at.
                if result.get("weather_at") is not None:
                    state.weather_at = result.get("weather_at")
                    state.weather_raw = result.get("weather_raw")
                state.last_error = None
                db.session.commit()
            except Exception as exc:
                _last_attack_debug = {"error": str(exc)[:500]}
                db.session.rollback()
                app.logger.exception("Wekings attack schedule update failed")
                state = db.session.get(GameAttackState, 1)
                # КРИТИЧНО: не стираем последнее сохранённое время при временной
                # ошибке сайта игры. Следующая попытка будет только в новый день.
                state.last_error = str(exc)[:1000]
                db.session.commit()
    finally:
        _attack_lock.release()


def start_attack_thread():
    threading.Thread(
        target=update_attack_schedule,
        daemon=True,
        name="wekings-attacks",
    ).start()



def start_daily_attack_if_needed():
    """Получает расписание Дракона/Змея не более одного успешного раза в сутки."""
    with app.app_context():
        state = db.session.get(GameAttackState, 1)
        now_local = datetime.now(ZoneInfo("Europe/Chisinau"))
        fetched_at = _as_utc(state.fetched_at) if state and state.fetched_at else None
        if fetched_at and not state.last_error:
            fetched_local = fetched_at.astimezone(ZoneInfo("Europe/Chisinau"))
            # Получили сегодняшнее расписание — больше не заходим в игру
            # в течение этого календарного дня. Истёкшее время не считается
            # причиной для нового запроса: расписание уже сохранено.
            if fetched_local.date() == now_local.date() and state.dragon_at and state.serpent_at:
                app.logger.info("Wekings attacks skipped: today's schedule already saved")
                return
    start_attack_thread()

def start_attack_on_boot_if_needed():
    # После deploy догоняем расписание только если сегодня ещё не было
    # успешного получения. Если уже получили — повторно в игру не заходим.
    start_daily_attack_if_needed()


def start_scan_on_boot_if_needed():
    """На старте возобновляет прерванный сбор или запускает самый первый."""
    with app.app_context():
        state = db.session.get(ScanState, 1)
        has_snapshots = db.session.query(PlayerSnapshot.id).first() is not None
        should_start = not has_snapshots or state.current_player_id > 1
    if should_start:
        start_scan_thread()


start_event_db_init()
start_optional_db_maintenance()

if os.getenv("SCAN_ENABLED", "true").lower() == "true":
    scheduler = BackgroundScheduler(timezone="Europe/Chisinau")
    scheduler.start()
    schedule_wars(scheduler, scan_wars)
    from war_history import schedule_history
    schedule_history(app, db, scheduler)

    def start_hourly_scan_if_needed():
        """Обновляет сегодняшний снимок раз в час.

        В БД сохраняются почасовые снимки, но API публикует только самый
        свежий снимок каждого дня. Поэтому сегодня виден текущий прирост от
        финального снимка вчера, а прошлые даты остаются целыми сутками.
        """
        with app.app_context():
            state = db.session.get(ScanState, 1)
            if state and state.running:
                app.logger.info("ForGlory hourly scan skipped: scan already running")
                return
            latest = db.session.query(db.func.max(PlayerSnapshot.batch_at)).scalar()
            now_local = datetime.now(ZoneInfo("Europe/Chisinau"))
            if latest:
                latest_local = latest
                if latest_local.tzinfo is None:
                    latest_local = latest_local.replace(tzinfo=timezone.utc)
                latest_local = latest_local.astimezone(ZoneInfo("Europe/Chisinau"))
                if (
                    latest_local.date() == now_local.date()
                    and latest_local.hour == now_local.hour
                ):
                    app.logger.info("ForGlory hourly scan skipped: current hour already updated")
                    return
            app.logger.info("ForGlory hourly scan starting for %s", now_local.isoformat())
        start_scan_thread()

    # Основной почасовой запуск на 02-й минуте каждого часа.
    scheduler.add_job(
        start_hourly_scan_if_needed,
        "cron",
        minute=2,
        id="wekings-hourly-scan",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=1800,
    )

    # Ежедневно чистим старые почасовые снимки в фоне.
    scheduler.add_job(
        _run_snapshot_cleanup_background,
        "cron",
        hour=4,
        minute=20,
        id="wekings-snapshot-cleanup",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=7200,
    )

    # После полуночи оставляем страховочные повторы первого снимка дня.
    for job_id, minute in (
        ("wekings-daily-retry-0007", 7),
        ("wekings-daily-retry-0012", 12),
        ("wekings-daily-retry-0022", 22),
    ):
        scheduler.add_job(
            start_hourly_scan_if_needed,
            "cron",
            hour=0,
            minute=minute,
            id=job_id,
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=1800,
        )

    if os.getenv("START_SCAN_ON_BOOT", "true").lower() == "true":
        scheduler.add_job(
            start_scan_on_boot_if_needed,
            "date",
            run_date=datetime.now(timezone.utc) + timedelta(seconds=60),
            id="wekings-first-scan",
            replace_existing=True,
        )
        # После deploy/перезапуска проверяем, есть ли отчёт за сегодняшний
        # день. Это позволяет догнать пропущенные 00:02 без ручного запуска.
        scheduler.add_job(
            start_hourly_scan_if_needed,
            "date",
            run_date=datetime.now(timezone.utc) + timedelta(seconds=45),
            id="wekings-daily-catchup-on-boot",
            replace_existing=True,
        )

    # Проверяем, нужно ли получить новое дневное расписание.
    # После успешного получения в этот день никаких повторных запросов нет.
    scheduler.add_job(
        start_daily_attack_if_needed,
        "interval",
        hours=1,
        id="wekings-attacks-retry",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=300,
    )

    # Расписание Дракона/Змея через сохранённую сессию пользователя 106.
    # Основная попытка после полуночи и страховочные повторы.
    for job_id, minute in (
        ("wekings-attacks-0002", 2),
        ("wekings-attacks-0007", 7),
        ("wekings-attacks-0012", 12),
        ("wekings-attacks-0022", 22),
    ):
        scheduler.add_job(
            start_daily_attack_if_needed,
            "cron",
            hour=0,
            minute=minute,
            id=job_id,
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=1800,
        )

    # После deploy не ждём следующего дня: проверяем Монаха через минуту.
    scheduler.add_job(
        start_attack_on_boot_if_needed,
        "date",
        run_date=datetime.now(timezone.utc) + timedelta(seconds=60),
        id="wekings-attacks-on-boot",
        replace_existing=True,
    )



# Admin growth reports use existing completed snapshots; no schema changes.
from growth_reports import register_growth_reports
register_growth_reports(app, db, PlayerSnapshot, completed_snapshot_dates,
                        game_date, _admin_required)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=True)
