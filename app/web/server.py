import os
import sqlite3
import secrets
from werkzeug.security import generate_password_hash, check_password_hash
import logging
from contextlib import closing
from math import ceil
from ipaddress import ip_address
import base64
import io
import tempfile
from pathlib import Path
from flask import send_file
from app.database import DB_PATH
from app.db_maintenance import RETENTION_CHOICES, RESTORE_PATH, backup_database, validate_backup, clear_all_logs
from functools import wraps
from datetime import date, datetime, timedelta, timezone
from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify, abort
from app.database import decay_warnings, get_conn, get_setting, set_setting
from app.config import Config
from app.audit import audit
from app.telegram_audit import ACTION_NAMES
from app.verification_web import verification_url, turnstile_ready, telegram_identity, verify_and_claim, finish_challenge, apply_verification

import pyotp
import qrcode

app = Flask(__name__, template_folder="templates", static_folder="static")
app.secret_key = os.getenv("WEB_SECRET", secrets.token_hex(32))
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")
# 生产环境建议在 .env 中设置 WEB_SECRET，并使用 HTTPS。

@app.context_processor
def inject_csrf():
    if '_csrf_token' not in session:
        session['_csrf_token'] = secrets.token_urlsafe(32)
    return {'csrf_token': session['_csrf_token']}

@app.before_request
def protect_state_changes():
    if request.method not in ('POST', 'PUT', 'PATCH', 'DELETE'):
        return
    # Public Mini App endpoint authenticates signed Telegram initData, not admin cookies.
    if request.path == '/verify/api/complete':
        return
    expected = session.get('_csrf_token', '')
    supplied = request.headers.get('X-CSRF-Token', '') or request.form.get('_csrf_token', '')
    if not expected or not supplied or not secrets.compare_digest(expected, supplied):
        abort(403, description='CSRF 校验失败，请刷新页面后重试')


# 注入版本号到所有模板
@app.context_processor
def inject_version():
    from app.config import APP_VERSION
    if APP_VERSION:
        version = APP_VERSION
    else:
        version = f'v{(datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y%m%d")}-dev'
    return dict(app_version=version)

def _load_admin_password_hash():
    """加载管理员密码哈希，自动从旧明文迁移"""
    # 新格式：数据库里存的是 werkzeug hash
    stored_hash = get_setting("admin_password_hash", "")
    if stored_hash and stored_hash.startswith(("pbkdf2:", "scrypt:")):
        return stored_hash
    # 旧格式迁移：数据库里存的是明文密码
    old_plain = get_setting("admin_password", "")
    if old_plain:
        h = generate_password_hash(old_plain)
        set_setting("admin_password_hash", h)
        set_setting("admin_password", "")  # 清除明文
        logger.info("Migrated admin password from plaintext to werkzeug hash")
        return h
    # 最后 fallback 到环境变量（首次启动）
    env_pwd = os.getenv("ADMIN_PASSWORD", "")
    if not env_pwd or env_pwd == "admin":
        raise RuntimeError("首次部署必须在 .env 设置强 ADMIN_PASSWORD（不能使用 admin）")
    h = generate_password_hash(env_pwd)
    set_setting("admin_password_hash", h)
    return h

ADMIN_PASSWORD_HASH = _load_admin_password_hash()

# 防暴力破解配置
MAX_LOGIN_ATTEMPTS = 5
LOCKOUT_MINUTES = 15

logger = logging.getLogger(__name__)

def verify_password(pwd: str) -> bool:
    """验证密码，兼容 werkzeug hash 格式"""
    global ADMIN_PASSWORD_HASH
    # 如果内存中的 hash 过期了（被其他线程更新），重新加载
    stored = get_setting("admin_password_hash", "")
    if stored and stored.startswith(("pbkdf2:", "scrypt:")) and stored != ADMIN_PASSWORD_HASH:
        ADMIN_PASSWORD_HASH = stored
    return check_password_hash(ADMIN_PASSWORD_HASH, pwd)

def get_client_ip():
    """Waitress 在确认代理可信后，将客户端地址写入 REMOTE_ADDR。"""
    return request.remote_addr

def _login_attempt_state(row, now):
    if not row:
        return 0, 0
    if row["locked_until"]:
        remaining = ceil((datetime.fromisoformat(row["locked_until"]) - now).total_seconds())
        return (row["attempts"], remaining) if remaining > 0 else (0, 0)
    if datetime.fromisoformat(row["last_attempt"]) <= now - timedelta(minutes=LOCKOUT_MINUTES):
        return 0, 0
    return row["attempts"], 0


def get_login_attempt_state(ip):
    with closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM login_attempts WHERE ip = ?", (ip,)).fetchone()
    return _login_attempt_state(row, datetime.now())


def record_login_attempt(ip: str, success: bool = False):
    """原子地更新同一个 IP 的失败记录，返回失败次数和剩余锁定秒数。"""
    with closing(get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        now = datetime.now()
        row = conn.execute("SELECT * FROM login_attempts WHERE ip = ?", (ip,)).fetchone()
        attempts, lock_seconds = _login_attempt_state(row, now)
        if lock_seconds:
            return attempts, lock_seconds
        if success:
            conn.execute("DELETE FROM login_attempts WHERE ip = ?", (ip,))
            return 0, 0

        attempts += 1
        locked_until = None
        if attempts >= MAX_LOGIN_ATTEMPTS:
            locked_until = now + timedelta(minutes=LOCKOUT_MINUTES)
            lock_seconds = LOCKOUT_MINUTES * 60
            logger.warning("IP %s locked until %s after %s failed attempts", ip, locked_until, attempts)
        conn.execute("""
            INSERT INTO login_attempts (ip, attempts, locked_until, last_attempt)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(ip) DO UPDATE SET attempts = excluded.attempts,
                locked_until = excluded.locked_until, last_attempt = excluded.last_attempt
        """, (ip, attempts, locked_until.isoformat(" ") if locked_until else None, now.isoformat(" ")))
        return attempts, lock_seconds

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("logged_in"):
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated

@app.route("/login", methods=["GET", "POST"])
def login():
    ip = get_client_ip()
    attempts, remaining_seconds = get_login_attempt_state(ip)

    if remaining_seconds:
        flash(f"登录过于频繁，请 {remaining_seconds // 60} 分 {remaining_seconds % 60} 秒后再试", "danger")
        return render_template("login.html", locked=True, remaining_seconds=remaining_seconds)

    remaining = MAX_LOGIN_ATTEMPTS - attempts

    if request.method == "POST":
        pwd = request.form.get("password", "")
        if verify_password(pwd):
            # 检查是否启用 TOTP 二步验证（需已确认）
            totp_secret = get_setting("totp_secret", "")
            totp_confirmed = get_setting("totp_confirmed", "0")
            if totp_secret and totp_confirmed == "1":
                session["pending_2fa"] = True
                return redirect(url_for("verify_2fa"))
            # 未启用 TOTP，直接登录
            _, remaining_seconds = record_login_attempt(ip, success=True)
            if remaining_seconds:
                return render_template("login.html", locked=True, remaining_seconds=remaining_seconds)
            session["logged_in"] = True
            audit("system",ip,"web_login_success")
            return redirect(url_for("dashboard"))
        else:
            attempts, remaining_seconds = record_login_attempt(ip)
            audit("system",ip,"web_login_failed")
            remaining = MAX_LOGIN_ATTEMPTS - attempts
            if remaining_seconds:
                flash(f"密码错误。登录过于频繁，已锁定 {LOCKOUT_MINUTES} 分钟", "danger")
                return render_template("login.html", locked=True, remaining_seconds=remaining_seconds)
            else:
                flash(f"密码错误，还剩 {remaining} 次机会", "warning")

    return render_template("login.html", locked=False, remaining_attempts=remaining)

@app.route("/logout")
def logout():
    audit("system",get_client_ip(),"web_logout")
    session.clear()
    return redirect(url_for("login"))

@app.route("/login/verify-2fa", methods=["GET", "POST"])
def verify_2fa():
    if not session.get("pending_2fa"):
        return redirect(url_for("login"))
    
    ip = get_client_ip()
    totp_secret = get_setting("totp_secret", "")
    if not totp_secret:
        session.clear()
        return redirect(url_for("login"))
    
    totp = pyotp.TOTP(totp_secret)
    
    if request.method == "POST":
        code = request.form.get("code", "").strip()
        if totp.verify(code):
            _, remaining_seconds = record_login_attempt(ip, success=True)
            if remaining_seconds:
                return render_template("login.html", locked=True, remaining_seconds=remaining_seconds)
            session.pop("pending_2fa", None)
            session["logged_in"] = True
            audit("system",ip,"web_login_success")
            return redirect(url_for("dashboard"))
        else:
            flash("验证码错误，请重试", "danger")
    
    return render_template("verify_2fa.html")

@app.route("/")
@login_required
def dashboard():
    conn = get_conn()
    c = conn.cursor()

    c.execute("SELECT COUNT(*) FROM users WHERE passed_verification = 1")
    verified = c.fetchone()[0]

    c.execute("SELECT COUNT(*) FROM violations")
    violations = c.fetchone()[0]

    c.execute("SELECT COUNT(*) FROM verification_sessions WHERE status = 'timeout'")
    timeouts = c.fetchone()[0]

    c.execute("SELECT COUNT(*) FROM verification_sessions WHERE status = 'passed'")
    verify_passed = c.fetchone()[0]

    c.execute("SELECT COUNT(*) FROM verification_sessions WHERE status = 'failed'")
    verify_failed = c.fetchone()[0]

    c.execute("""
        SELECT reason, COUNT(*) as cnt FROM violations
        GROUP BY reason ORDER BY cnt DESC LIMIT 8
    """)
    top_reasons = c.fetchall()

    c.execute("""
        SELECT user_id, username, warning_count, passed_verification
        FROM users ORDER BY warning_count DESC LIMIT 10
    """)
    top_users = c.fetchall()

    c.execute("""
        SELECT strftime('%Y-%m-%d', created_at) as day, COUNT(*) as cnt
        FROM violations GROUP BY day ORDER BY day DESC LIMIT 7
    """)
    daily_violations = c.fetchall()

    conn.close()
    return render_template("dashboard.html",
        verified=verified,
        violations=violations,
        timeouts=timeouts,
        verify_passed=verify_passed,
        verify_failed=verify_failed,
        top_reasons=top_reasons,
        top_users=top_users,
        daily_violations=daily_violations,
    )

@app.route("/violations")
@login_required
def violations():
    page = max(1, request.args.get("page", 1, type=int))
    per_page = 20
    search = request.args.get("search", "")
    today = datetime.now(timezone.utc).date().isoformat()
    selected_date = request.args.get("date", "")
    conditions = []
    params = []
    if selected_date:
        try:
            selected_date = date.fromisoformat(selected_date).isoformat()
        except ValueError:
            abort(400, description="请选择有效日期")
        conditions.append("date(v.created_at) = ?")
        params.append(selected_date)
    if search:
        conditions.append("(v.reason LIKE ? OR v.message_text LIKE ?)")
        params.extend((f"%{search}%", f"%{search}%"))
    where = "WHERE " + " AND ".join(conditions) if conditions else ""

    conn = get_conn()
    try:
        dates = conn.execute("""
            SELECT DISTINCT date(created_at) AS day
            FROM violations WHERE date(created_at) < ? ORDER BY day DESC
        """, (today,)).fetchall()
        total = conn.execute(f"SELECT COUNT(*) FROM violations v {where}", params).fetchone()[0]
        total_pages = (total + per_page - 1) // per_page
        page = min(page, max(1, total_pages))
        rows = conn.execute(f"""
            SELECT v.*, u.username FROM violations v
            LEFT JOIN users u ON v.user_id = u.user_id
            {where}
            ORDER BY v.created_at DESC, v.id DESC LIMIT ? OFFSET ?
        """, (*params, per_page, (page - 1) * per_page)).fetchall()
    finally:
        conn.close()

    return render_template(
        "violations.html", rows=rows, page=page, total_pages=total_pages,
        search=search, total=total, selected_date=selected_date,
        today=today, history_dates=[row["day"] for row in dates],
    )

@app.route("/users")
@login_required
def users():
    page = request.args.get("page", 1, type=int)
    per_page = 20
    offset = (page - 1) * per_page

    conn = get_conn()
    c = conn.cursor()
    c.execute("""
        SELECT u.*, (SELECT GROUP_CONCAT(chat_id || ':' || until_ts, ', ') FROM member_observation mo WHERE mo.user_id=u.user_id AND mo.until_ts > strftime('%s','now')) AS observation_info FROM users u ORDER BY first_seen DESC LIMIT ? OFFSET ?
    """, (per_page, offset))
    rows = c.fetchall()
    c.execute("SELECT COUNT(*) FROM users")
    total = c.fetchone()[0]
    conn.close()
    total_pages = (total + per_page - 1) // per_page
    return render_template("users.html", rows=rows, page=page, total_pages=total_pages, total=total)

@app.route("/users/<int:user_id>/reset-warnings", methods=["POST"])
@login_required
def reset_user_warnings(user_id):
    conn=get_conn()
    conn.execute("UPDATE users SET warning_count=0 WHERE user_id=?",(user_id,))
    conn.commit();conn.close()
    audit("web_admin", get_client_ip(), "reset_warnings", user_id)
    flash(f"用户 {user_id} 警告次数已重置；不会自动解除 Telegram 禁言或封禁", "success")
    return redirect(url_for('users',page=request.form.get('page',1)))

@app.route("/users/<int:user_id>/end-observation", methods=["POST"])
@login_required
def end_user_observation(user_id):
    from app.observation import end_observation
    try:
        end_observation(user_id)
    except Exception:
        logger.exception("提前解除观察期失败")
        flash("部分群组权限恢复失败，请检查机器人权限后重试", "danger")
        return redirect(url_for("users"))
    audit("web_admin", get_client_ip(), "end_observation", user_id)
    flash(f"用户 {user_id} 的所有群组观察期已解除；不会改变入群验证禁言状态", "success")
    return redirect(url_for('users',page=request.form.get('page',1)))

@app.route('/audit')
@login_required
def audit_page():
    categories = {
        "bot": "机器人操作", "violation": "违规事件", "system": "系统日志",
        "web_admin": "网页管理员", "tg_admin": "群组管理员",
    }
    actions = {**ACTION_NAMES, "content_violation": "内容违规", "flood_violation": "刷屏违规"}
    category = request.args.get("category", "")
    search = request.args.get("search", "").strip()[:100]
    page = max(1, request.args.get("page", 1, type=int))
    per_page = 50
    clauses = []
    params = []
    if category in categories:
        clauses.append("category = ?")
        params.append(category)
    if search:
        matching_actions = [key for key, label in actions.items() if search in label]
        fields = ["actor LIKE ?", "action LIKE ?", "target LIKE ?", "detail LIKE ?"]
        params.extend([f"%{search}%"] * len(fields))
        if matching_actions:
            placeholders = ", ".join("?" for _ in matching_actions)
            fields.append(f"action IN ({placeholders})")
            params.extend(matching_actions)
        clauses.append("(" + " OR ".join(fields) + ")")
    where = "WHERE " + " AND ".join(clauses) if clauses else ""
    with closing(get_conn()) as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM audit_logs {where}", params).fetchone()[0]
        total_pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, total_pages)
        rows = conn.execute(
            f"SELECT * FROM audit_logs {where} ORDER BY id DESC LIMIT ? OFFSET ?",
            (*params, per_page, (page - 1) * per_page),
        ).fetchall()
    return render_template(
        "audit.html", rows=rows, datetime=datetime, utc=timezone.utc, category=category,
        categories=categories, actions=actions, search=search, total=total,
        page=page, total_pages=total_pages, log_retention_days=get_setting("log_retention_days", "7"),
    )

@app.route("/verify", methods=["GET"])
def public_verify_page():
    if not turnstile_ready():
        abort(503, description="验证页面尚未配置")
    # Refuse wrong hosts; a site key must only be served from the configured domain.
    from urllib.parse import urlparse
    configured = urlparse(verification_url())
    if request.host.split(":")[0].lower() != configured.hostname.lower():
        abort(404)
    response = app.make_response(render_template("turnstile_verify.html", site_key=get_setting("turnstile_site_key", "")))
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = ("default-src 'none'; script-src 'self' 'unsafe-inline' https://telegram.org https://challenges.cloudflare.com; "
        "frame-src https://challenges.cloudflare.com; connect-src 'self' https://challenges.cloudflare.com; "
        "style-src 'self' 'unsafe-inline' https://challenges.cloudflare.com; img-src 'self' data: https://challenges.cloudflare.com;")
    return response


@app.route("/verify/api/complete", methods=["POST"])
def complete_public_verification():
    if not turnstile_ready():
        return jsonify(ok=False, message="验证功能暂不可用"), 503
    from urllib.parse import urlparse
    configured = urlparse(verification_url())
    if request.host.split(":")[0].lower() != configured.hostname.lower():
        abort(404)
    origin = request.headers.get("Origin", "")
    if origin and origin != f"{configured.scheme}://{configured.netloc}":
        abort(403)
    if request.content_length and request.content_length > 16384:
        abort(413)
    if not request.is_json:
        abort(415)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400)
    try:
        user_id = telegram_identity(data.get("init_data"))
        challenge = data.get("challenge", "")
        cf_token = data.get("turnstile_token", "")
        if not isinstance(challenge, str) or len(challenge) > 128:
            raise ValueError("验证会话无效")
        row = verify_and_claim(user_id, challenge, cf_token)
        try:
            apply_verification(row, user_id)
        except Exception:
            finish_challenge(challenge, "failed")
            audit("system", "bot", "verification_failed", user_id, f"chat={row['chat_id']}")
            raise
        finish_challenge(challenge, "passed")
        return jsonify(ok=True, message="✅ 验证成功，已完成入群审核。")
    except ValueError as exc:
        return jsonify(ok=False, message=str(exc)), 400
    except Exception:
        logger.exception("Mini App verification processing failed")
        return jsonify(ok=False, message="服务器处理失败，请联系管理员或重新申请"), 503


@app.route("/settings/verification", methods=["POST"])
@login_required
def save_verification_settings():
    """Independent form; must not touch any other robot switches."""
    from urllib.parse import urlparse
    data = request.form
    if data.get("verification_form_marker") != "web_verification":
        abort(400)
    mode = data.get("verification_mode", "math")
    level = data.get("math_difficulty", "medium")
    if mode not in ("math", "cloudflare") or level not in ("easy", "medium", "hard"):
        abort(400)
    url = data.get("turnstile_verify_url", "").strip().rstrip("/")
    site_key = data.get("turnstile_site_key", "").strip()
    secret = data.get("turnstile_secret_key", "").strip()
    if url:
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ("", "/"):
            flash("验证域名必须是 HTTPS 根地址，不得包含路径、参数或账户信息", "danger")
            return redirect(url_for("settings"))
    if len(url) > 255 or len(site_key) > 255 or len(secret) > 255:
        abort(400)
    final_url = url or get_setting("turnstile_verify_url", "")
    final_site_key = site_key or get_setting("turnstile_site_key", "")
    final_secret = secret or get_setting("turnstile_secret_key", "")
    if mode == "cloudflare" and not (final_url and final_site_key and final_secret):
        flash("启用 Cloudflare 前请填写验证域名、Site Key、Secret Key", "danger")
        return redirect(url_for("settings"))
    # All settings are validated before any write.
    for key, value in (("verification_mode", mode), ("math_difficulty", level),
                       ("turnstile_verify_url", final_url), ("turnstile_site_key", final_site_key),
                       ("turnstile_secret_key", final_secret)):
        set_setting(key, value)
    audit("web_admin", get_client_ip(), "verification_settings_changed", mode)
    flash("验证配置已保存，不影响其他机器人开关。新会话使用新的验证方式。", "success")
    return redirect(url_for("settings"))


@app.route("/settings/logs/retention", methods=["POST"])
@login_required
def save_log_retention_route():
    days = request.form.get("log_retention_days", "7")
    if days not in RETENTION_CHOICES:
        abort(400)
    set_setting("log_retention_days", days)
    audit("web_admin", get_client_ip(), "log_retention_changed", days)
    flash("日志保留期限已保存，将在下一次定时清理时生效", "success")
    return redirect(url_for("settings"))


@app.route("/settings/logs/clear", methods=["POST"])
@login_required
def clear_logs_route():
    if request.form.get("confirmation", "").strip() != "清空所有日志":
        flash("二次确认失败：请输入“清空所有日志”", "danger")
        return redirect(url_for("settings"))
    if not verify_password(request.form.get("admin_password_confirm", "")):
        flash("管理员密码验证失败", "danger")
        return redirect(url_for("settings"))
    audit_count, violation_count = clear_all_logs()
    # Intentionally do not audit this action to keep the log tables empty.
    logger.warning("All database logs cleared by web administrator: audit=%s violations=%s",
                   audit_count, violation_count)
    flash(f"已清理 {audit_count} 条审计日志和 {violation_count} 条违规日志；用户警告次数不受影响", "success")
    return redirect(url_for("settings"))


@app.route("/settings/database/export", methods=["POST"])
@login_required
def export_database_route():
    if not verify_password(request.form.get("admin_password_confirm", "")):
        abort(403, description="管理员密码验证失败")
    # Backup API produces a consistent SQLite snapshot, including WAL changes.
    with tempfile.TemporaryDirectory(prefix="tg-guard-export-") as tmp:
        path = os.path.join(tmp, "backup.sqlite3")
        backup_database(path)
        with open(path, "rb") as handle:
            payload = handle.read()
    response = send_file(io.BytesIO(payload), as_attachment=True,
                         download_name=f"tg-group-guard-{datetime.now().strftime('%Y%m%d-%H%M%S')}.sqlite3",
                         mimetype="application/octet-stream")
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.route("/settings/database/import", methods=["POST"])
@login_required
def import_database_route():
    if request.form.get("confirmation", "").strip() != "确认恢复数据库":
        flash("请先完成二次确认", "danger")
        return redirect(url_for("settings"))
    if not verify_password(request.form.get("admin_password_confirm", "")):
        flash("管理员密码验证失败", "danger")
        return redirect(url_for("settings"))
    upload = request.files.get("database_file")
    if not upload or not upload.filename:
        flash("请选择 SQLite 备份文件", "danger")
        return redirect(url_for("settings"))
    if request.content_length and request.content_length > 50 * 1024 * 1024:
        abort(413)
    if os.path.exists(RESTORE_PATH):
        flash("已有等待重启恢复的数据库，请先重启服务", "warning")
        return redirect(url_for("settings"))
    os.makedirs(os.path.dirname(RESTORE_PATH) or ".", exist_ok=True)
    tmp_path = RESTORE_PATH + ".upload"
    try:
        with open(tmp_path, "xb") as output:
            os.chmod(tmp_path, 0o600)
            total = 0
            while True:
                chunk = upload.stream.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > 50 * 1024 * 1024:
                    raise ValueError("文件超过 50MB 限制")
                output.write(chunk)
        validate_backup(tmp_path)
        os.replace(tmp_path, RESTORE_PATH)
    except (ValueError, sqlite3.Error, OSError) as exc:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        logger.warning("Database import rejected: %s", exc)
        flash(f"导入失败：{exc}", "danger")
        return redirect(url_for("settings"))
    flash("备份已验证并暂存。请立即重启整个机器人服务，启动时将自动恢复；原数据库会保留为 .pre-restore.bak", "warning")
    return redirect(url_for("settings"))


@app.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    global ADMIN_PASSWORD_HASH
    if request.method == "POST":
        data = request.form
        # Reject partial/misrouted submissions; missing checkboxes must not disable every feature.
        if data.get("settings_form_marker") != "robot_configuration":
            abort(400, description="无效的配置表单，请刷新页面后重试")
        warning_decay_days = data.get("warning_decay_days")
        if warning_decay_days is not None:
            try:
                warning_decay_days = int(warning_decay_days)
            except ValueError:
                abort(400, description="警告扣减天数必须是 0 到 36500 之间的整数")
            if not 0 <= warning_decay_days <= 36500:
                abort(400, description="警告扣减天数必须是 0 到 36500 之间的整数")
        # 处理密码：留空则不修改
        new_password = data.get("admin_password", "").strip()
        if new_password:
            ADMIN_PASSWORD_HASH = generate_password_hash(new_password)
            set_setting("admin_password_hash", ADMIN_PASSWORD_HASH)
            set_setting("admin_password", "")  # 清除旧明文
        # 配置直接存数据库（即时生效，无需重启，不需要写 .env）
        verify_timeout = data.get('verify_timeout', str(Config.VERIFY_TIMEOUT)).strip()
        max_warnings = data.get('max_warnings', str(Config.MAX_WARNINGS)).strip()
        mute_duration = data.get('mute_duration', str(Config.MUTE_DURATION)).strip()
        # 保存到数据库（即时生效，无需重启）
        set_setting("verify_timeout", verify_timeout)
        set_setting("max_warnings", max_warnings)
        if warning_decay_days is not None:
            set_setting("warning_decay_days", str(warning_decay_days))
            decay_warnings()
        audit("web_admin",get_client_ip(),"settings_changed")
        set_setting("mute_duration", mute_duration)
        warning_limit_action = data.get('warning_limit_action', 'ban')
        set_setting('warning_limit_action', warning_limit_action if warning_limit_action in ('ban', 'kick', 'ban_and_kick') else 'ban')
        for key in ('direct_join_verify_enabled','join_approval_enabled','ocr_enabled','smart_ocr_enabled','image_hash_enabled','observation_enabled','observation_block_images','observation_block_links','observation_block_emoji'):
            set_setting(key, '1' if data.get(key) else '0')
        for key,default,minimum,maximum in (('direct_verify_timeout',300,60,900),('join_approval_timeout',300,60,900),('observation_hours',24,0,720),('image_hash_distance',6,0,16)):
            raw=data.get(key,str(default))
            try: value=max(minimum,min(maximum,int(raw)))
            except (TypeError,ValueError):value=default
            set_setting(key,str(value))
        # 保存欢迎语到数据库（即时生效）
        welcome_msg = data.get("welcome_message", "").strip()
        set_setting("welcome_message", welcome_msg)
        welcome_delete_delay = data.get("welcome_delete_delay", "60").strip()
        if welcome_delete_delay.isdigit():
            set_setting("welcome_delete_delay", welcome_delete_delay)

        # 保存链接过滤设置
        set_setting("link_filter_enabled", "1" if data.get("link_filter_enabled") else "0")
        set_setting("link_filter_tg_invite", "1" if data.get("link_filter_tg_invite") else "0")
        set_setting("link_filter_short_url", "1" if data.get("link_filter_short_url") else "0")
        set_setting("link_filter_all_url", "1" if data.get("link_filter_all_url") else "0")

        # 保存防刷屏设置
        set_setting("antiflood_enabled", "1" if data.get("antiflood_enabled") else "0")
        antiflood_seconds = data.get("antiflood_seconds", "10").strip()
        if antiflood_seconds.isdigit():
            set_setting("antiflood_seconds", str(max(3, min(300, int(antiflood_seconds)))))
        antiflood_count = data.get("antiflood_count", "5").strip()
        if antiflood_count.isdigit():
            set_setting("antiflood_count", str(max(2, min(50, int(antiflood_count)))))
        set_setting("antiflood_action", data.get("antiflood_action", "mute"))

        # 保存白名单群
        allowed_chat_ids = data.get("allowed_chat_ids", "").strip()
        set_setting("allowed_chat_ids", allowed_chat_ids)

        # 保存机器人白名单
        bot_whitelist = data.get("bot_whitelist", "").strip()
        set_setting("bot_whitelist", bot_whitelist)

        # 保存用户白名单
        user_whitelist = data.get("user_whitelist", "").strip()
        set_setting("user_whitelist", user_whitelist)

        flash("配置已保存", "success")
        return redirect(url_for("settings"))

    welcome_message = get_setting("welcome_message", "")
    welcome_delete_delay = get_setting("welcome_delete_delay", "60")
    link_settings = {
        "enabled": get_setting("link_filter_enabled", "1") == "1",
        "tg_invite": get_setting("link_filter_tg_invite", "1") == "1",
        "short_url": get_setting("link_filter_short_url", "1") == "1",
        "all_url": get_setting("link_filter_all_url", "0") == "1",
    }
    antiflood_settings = {
        "enabled": get_setting("antiflood_enabled", "1") == "1",
        "seconds": get_setting("antiflood_seconds", "10"),
        "count": get_setting("antiflood_count", "5"),
        "action": get_setting("antiflood_action", "mute"),
    }
    allowed_chat_ids = get_setting("allowed_chat_ids", "")
    bot_whitelist = get_setting("bot_whitelist", "")
    user_whitelist = get_setting("user_whitelist", "")
    # 从 DB 读取（即时生效），fallback 到 Config 默认值
    db_verify_timeout = get_setting("verify_timeout", str(Config.VERIFY_TIMEOUT))
    db_max_warnings = get_setting("max_warnings", str(Config.MAX_WARNINGS))
    db_mute_duration = get_setting("mute_duration", str(Config.MUTE_DURATION))
    totp_secret = get_setting("totp_secret", "")
    totp_confirmed = get_setting("totp_confirmed", "0")
    totp_enabled = bool(totp_secret and totp_confirmed == "1")
    totp_pending = bool(totp_secret and totp_confirmed != "1")
    totp_qr = ""
    totp_secret_display = ""
    if totp_pending:
        totp_obj = pyotp.TOTP(totp_secret)
        uri = totp_obj.provisioning_uri(name="admin", issuer_name="TG-Group-Guard")
        img = qrcode.make(uri)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        totp_qr = f"data:image/png;base64,{base64.b64encode(buf.getvalue()).decode()}"
        totp_secret_display = totp_secret
    return render_template("settings.html", config=Config, admin_password="",
                           welcome_message=welcome_message, welcome_delete_delay=welcome_delete_delay,
                           link_settings=link_settings, antiflood_settings=antiflood_settings,
                           allowed_chat_ids=allowed_chat_ids, bot_whitelist=bot_whitelist,
                           user_whitelist=user_whitelist,
                           verify_timeout=db_verify_timeout, max_warnings=db_max_warnings,
                           mute_duration=db_mute_duration,
                           warning_decay_days=get_setting("warning_decay_days", "0"),
                           warning_limit_action=get_setting('warning_limit_action', 'ban'),
                           verification_mode=get_setting('verification_mode', 'math'),
                           math_difficulty=get_setting('math_difficulty', 'medium'),
                           turnstile_verify_url=get_setting('turnstile_verify_url', ''),
                           turnstile_site_key=get_setting('turnstile_site_key', ''),
                           turnstile_secret_is_set=bool(get_setting('turnstile_secret_key', '')),
                           log_retention_days=get_setting('log_retention_days', '7'),
                           guard_settings={key:get_setting(key,default) for key,default in {
                             'direct_join_verify_enabled':'1','direct_verify_timeout':'300','join_approval_enabled':'1','join_approval_timeout':'300','ocr_enabled':'1','smart_ocr_enabled':'1',
                             'image_hash_enabled':'1','image_hash_distance':'6','observation_enabled':'1',
                             'observation_hours':'24','observation_block_images':'1','observation_block_links':'1','observation_block_emoji':'0'}.items()},
                           totp_enabled=totp_enabled, totp_pending=totp_pending,
                           totp_qr=totp_qr, totp_secret_display=totp_secret_display)

# ==================== TOTP 二步验证 ====================

@app.route("/settings/2fa/enable", methods=["POST"])
@login_required
def enable_2fa():
    """启用 TOTP：生成密钥，返回 QR 码"""
    secret = pyotp.random_base32()
    set_setting("totp_secret", secret)
    set_setting("totp_confirmed", "0")  # 待确认
    # 生成 provisioning URI
    totp = pyotp.TOTP(secret)
    uri = totp.provisioning_uri(name="admin", issuer_name="TG-Group-Guard")
    # 生成 QR 码为 base64 data URL
    img = qrcode.make(uri)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    qr_b64 = base64.b64encode(buf.getvalue()).decode()
    return jsonify({"success": True, "secret": secret, "qr": f"data:image/png;base64,{qr_b64}"})

@app.route("/settings/2fa/confirm", methods=["POST"])
@login_required
def confirm_2fa():
    """确认 TOTP 设置：验证用户能用当前 secret 生成正确验证码"""
    code = request.form.get("code", "").strip()
    secret = get_setting("totp_secret", "")
    if not secret:
        return jsonify({"success": False, "error": "2FA 未启用，请先点击启用"}), 400
    totp = pyotp.TOTP(secret)
    if not totp.verify(code):
        return jsonify({"success": False, "error": "验证码错误"}), 400
    set_setting("totp_confirmed", "1")
    return jsonify({"success": True, "message": "验证码正确，2FA 已确认启用"})

@app.route("/settings/2fa/disable", methods=["POST"])
@login_required
def disable_2fa():
    """禁用 TOTP：需要输入当前验证码确认"""
    code = request.form.get("code", "").strip()
    secret = get_setting("totp_secret", "")
    if not secret:
        return jsonify({"success": False, "error": "2FA 未启用"}), 400
    totp = pyotp.TOTP(secret)
    if not totp.verify(code):
        return jsonify({"success": False, "error": "验证码错误"}), 400
    set_setting("totp_secret", "")
    set_setting("totp_confirmed", "")
    return jsonify({"success": True, "message": "2FA 已禁用"})

@app.route("/settings/2fa/cancel", methods=["POST"])
@login_required
def cancel_2fa():
    """取消待确认的 TOTP 设置"""
    set_setting("totp_secret", "")
    set_setting("totp_confirmed", "")
    return jsonify({"success": True, "message": "2FA 设置已取消"})

# ==================== 安全日志 ====================

@app.route("/security")
@login_required
def security_log():
    conn = get_conn()
    c = conn.cursor()
    c.execute("""
        SELECT ip, attempts, locked_until, last_attempt
        FROM login_attempts
        ORDER BY last_attempt DESC
    """)
    raw_rows = c.fetchall()
    conn.close()

    # 在 Python 中计算锁定状态（避免 SQLite 与 Python 时区差异）
    rows = []
    now = datetime.now()
    for row in raw_rows:
        is_locked = False
        if row["locked_until"]:
            locked_until = datetime.fromisoformat(row["locked_until"]) if isinstance(row["locked_until"], str) else row["locked_until"]
            is_locked = now < locked_until
        rows.append({
            "ip": row["ip"],
            "attempts": row["attempts"],
            "is_locked": is_locked,
            "locked_until": row["locked_until"],
            "last_attempt": row["last_attempt"],
        })

    return render_template("security.html", rows=rows, max_attempts=MAX_LOGIN_ATTEMPTS, lockout_minutes=LOCKOUT_MINUTES)

@app.route("/api/security/unlock/<ip>", methods=["POST"])
@login_required
def unlock_ip(ip):
    conn = get_conn()
    c = conn.cursor()
    c.execute("DELETE FROM login_attempts WHERE ip = ?", (ip,))
    conn.commit()
    conn.close()
    flash(f"已解锁 IP: {ip}", "success")
    return redirect(url_for("security_log"))

# ==================== 违禁词管理 ====================

@app.route("/keywords")
@login_required
def keywords():
    conn = get_conn()
    c = conn.cursor()
    c.execute("SELECT * FROM blocked_keywords ORDER BY hit_count DESC, created_at DESC")
    rows = c.fetchall()
    c.execute("SELECT COUNT(*) FROM blocked_keywords WHERE enabled = 1")
    enabled_count = c.fetchone()[0]
    c.execute("SELECT COUNT(*) FROM blocked_keywords")
    total_count = c.fetchone()[0]
    conn.close()
    return render_template("keywords.html", rows=rows, enabled_count=enabled_count, total_count=total_count)

@app.route("/api/keywords", methods=["POST"])
@login_required
def api_add_keyword():
    data = request.get_json() or request.form
    keyword = (data.get("keyword") or "").strip()
    if not keyword:
        return jsonify({"success": False, "error": "关键词不能为空"}), 400
    conn = get_conn()
    c = conn.cursor()
    try:
        c.execute("INSERT INTO blocked_keywords (keyword) VALUES (?)", (keyword,))
        conn.commit()
        conn.close()
        return jsonify({"success": True, "message": f"已添加违禁词: {keyword}"})
    except sqlite3.IntegrityError:
        conn.close()
        return jsonify({"success": False, "error": "该关键词已存在"}), 409

@app.route("/api/keywords/<int:kid>", methods=["DELETE"])
@login_required
def api_delete_keyword(kid):
    conn = get_conn()
    c = conn.cursor()
    c.execute("DELETE FROM blocked_keywords WHERE id = ?", (kid,))
    conn.commit()
    deleted = c.rowcount
    conn.close()
    if deleted:
        return jsonify({"success": True, "message": "已删除"})
    return jsonify({"success": False, "error": "关键词不存在"}), 404

@app.route("/api/keywords/<int:kid>/toggle", methods=["POST"])
@login_required
def api_toggle_keyword(kid):
    conn = get_conn()
    c = conn.cursor()
    c.execute("UPDATE blocked_keywords SET enabled = CASE WHEN enabled = 1 THEN 0 ELSE 1 END WHERE id = ?", (kid,))
    conn.commit()
    updated = c.rowcount
    c.execute("SELECT enabled, keyword FROM blocked_keywords WHERE id = ?", (kid,))
    row = c.fetchone()
    conn.close()
    if updated and row:
        status = "启用" if row["enabled"] else "禁用"
        return jsonify({"success": True, "enabled": bool(row["enabled"]), "keyword": row["keyword"], "message": f"已{status}: {row['keyword']}"})
    return jsonify({"success": False, "error": "关键词不存在"}), 404

# ==================== 自动回复管理 ====================

@app.route("/auto_replies")
@login_required
def auto_replies():
    conn = get_conn()
    c = conn.cursor()
    c.execute("SELECT * FROM auto_replies ORDER BY created_at DESC")
    rows = c.fetchall()
    conn.close()
    return render_template("auto_replies.html", rows=rows)

@app.route("/api/auto_replies", methods=["POST"])
@login_required
def api_add_auto_reply():
    data = request.get_json() or request.form
    keyword = (data.get("keyword") or "").strip()
    reply_text = (data.get("reply_text") or "").strip()
    if not keyword or not reply_text:
        return jsonify({"success": False, "error": "关键词和回复内容不能为空"}), 400
    conn = get_conn()
    c = conn.cursor()
    c.execute("INSERT INTO auto_replies (keyword, reply_text) VALUES (?, ?)", (keyword, reply_text))
    conn.commit()
    conn.close()
    return jsonify({"success": True, "message": f"已添加自动回复: {keyword}"})

@app.route("/api/auto_replies/<int:rid>", methods=["DELETE"])
@login_required
def api_delete_auto_reply(rid):
    conn = get_conn()
    c = conn.cursor()
    c.execute("DELETE FROM auto_replies WHERE id = ?", (rid,))
    conn.commit()
    deleted = c.rowcount
    conn.close()
    if deleted:
        return jsonify({"success": True, "message": "已删除"})
    return jsonify({"success": False, "error": "规则不存在"}), 404

@app.route("/api/auto_replies/<int:rid>/toggle", methods=["POST"])
@login_required
def api_toggle_auto_reply(rid):
    conn = get_conn()
    c = conn.cursor()
    c.execute("UPDATE auto_replies SET enabled = CASE WHEN enabled = 1 THEN 0 ELSE 1 END WHERE id = ?", (rid,))
    conn.commit()
    updated = c.rowcount
    c.execute("SELECT enabled, keyword FROM auto_replies WHERE id = ?", (rid,))
    row = c.fetchone()
    conn.close()
    if updated and row:
        status = "启用" if row["enabled"] else "禁用"
        return jsonify({"success": True, "enabled": bool(row["enabled"]), "keyword": row["keyword"], "message": f"已{status}: {row['keyword']}"})
    return jsonify({"success": False, "error": "规则不存在"}), 404

@app.route("/api/stats")
@login_required
def api_stats():
    conn = get_conn()
    c = conn.cursor()
    c.execute("SELECT COUNT(*) FROM users WHERE passed_verification = 1")
    verified = c.fetchone()[0]
    c.execute("SELECT COUNT(*) FROM violations")
    violations = c.fetchone()[0]
    c.execute("SELECT COUNT(*) FROM verification_sessions WHERE status = 'pending'")
    pending = c.fetchone()[0]
    conn.close()
    return {"verified": verified, "violations": violations, "pending_verify": pending}

def run_web(host="0.0.0.0", port=8080):
    from waitress import serve
    proxy_ip = os.getenv("TRUSTED_PROXY_IP", "").strip()
    if proxy_ip:
        try:
            proxy_ip = str(ip_address(proxy_ip))
        except ValueError:
            raise ValueError("TRUSTED_PROXY_IP 必须是单个代理 IP 地址") from None

    proxy_options = {}
    if proxy_ip:
        proxy_options = {
            "trusted_proxy": proxy_ip,
            "trusted_proxy_count": 1,
            "trusted_proxy_headers": {"x-forwarded-for"},
        }
    serve(app, host=host, port=port, threads=8, clear_untrusted_proxy_headers=True, **proxy_options)
