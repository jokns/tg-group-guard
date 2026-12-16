import sqlite3
import os
from contextlib import closing

DB_PATH = os.getenv("DB_PATH", "/data/bot.db")

def get_conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = get_conn()
    # 启用 WAL 模式，支持 Bot 和 Web 并发读写
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    c = conn.cursor()
    c.execute('''
        CREATE TABLE IF NOT EXISTS verification_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            question TEXT,
            answer TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            status TEXT DEFAULT 'pending'
        )
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            passed_verification INTEGER DEFAULT 0,
            warning_count INTEGER DEFAULT 0
        )
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS violations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            message_text TEXT,
            reason TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    # 从旧版违规日志恢复计时。日志已清理的用户从升级时开始计时。
    c.execute("BEGIN IMMEDIATE")
    columns = {row[1] for row in c.execute("PRAGMA table_info(users)")}
    if "warning_decay_anchor" not in columns:
        c.execute("ALTER TABLE users ADD COLUMN warning_decay_anchor INTEGER")
        c.execute("""
            WITH latest AS (
                SELECT user_id, MAX(CAST(strftime('%s', created_at) AS INTEGER)) AS last_violation
                FROM violations GROUP BY user_id
            )
            UPDATE users
            SET warning_decay_anchor = COALESCE(
                (SELECT last_violation FROM latest WHERE latest.user_id = users.user_id),
                CAST(strftime('%s', 'now') AS INTEGER)
            )
            WHERE warning_count > 0
        """)
    # 保存机器人发出的警告消息 ID，踢出/封禁后可清理历史警告。
    c.execute('''CREATE TABLE IF NOT EXISTS warning_messages (
        chat_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (chat_id, message_id)
    )''')
    c.execute("CREATE INDEX IF NOT EXISTS idx_warning_messages_user ON warning_messages(chat_id, user_id)")
    # 违禁词表
    c.execute('''
        CREATE TABLE IF NOT EXISTS blocked_keywords (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            keyword TEXT NOT NULL UNIQUE,
            enabled INTEGER DEFAULT 1,
            hit_count INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    conn.commit()
    # 初始化默认违禁词（如果不存在）
    _init_default_keywords(c)
    # 登录尝试记录表（防暴力破解）
    c.execute('''
        CREATE TABLE IF NOT EXISTS login_attempts (
            ip TEXT PRIMARY KEY,
            attempts INTEGER DEFAULT 0,
            locked_until TIMESTAMP,
            last_attempt TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    # 通用配置表
    c.execute('''
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    # 自动回复表
    c.execute('''
        CREATE TABLE IF NOT EXISTS auto_replies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            keyword TEXT NOT NULL,
            reply_text TEXT NOT NULL,
            enabled INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # 初始化默认欢迎语
    c.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
              ("welcome_message", "🎉 欢迎 {mention} 加入群组！\n\n✅ 验证已通过，你现在可以正常发言了。\n\n请遵守群规，文明交流~"))
    # 初始化 TOTP 配置
    c.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", ("totp_secret", ""))
    c.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", ("totp_enabled", "0"))
    c.execute("""CREATE TABLE IF NOT EXISTS join_requests (
        chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, token TEXT NOT NULL,
        answer_hash TEXT NOT NULL, expires_at INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(chat_id,user_id))""")
    c.execute("""CREATE TABLE IF NOT EXISTS member_observation (
        chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, until_ts INTEGER NOT NULL,
        PRIMARY KEY(chat_id,user_id))""")
    c.execute("""CREATE TABLE IF NOT EXISTS image_fingerprints (
        chat_id INTEGER NOT NULL, image_hash TEXT NOT NULL, is_spam INTEGER NOT NULL,
        created_at INTEGER NOT NULL)""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_image_fingerprints ON image_fingerprints(chat_id, created_at)")
    c.execute("""CREATE TABLE IF NOT EXISTS direct_join_verifications (
        chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, token TEXT NOT NULL,
        session_id INTEGER NOT NULL, expires_at INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending', message_id INTEGER,
        PRIMARY KEY(chat_id,user_id))""")
    # Web verification challenges: one-time, bound to Telegram identity and group.
    c.execute("""CREATE TABLE IF NOT EXISTS welcome_delivery (
        chat_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        delivered_at INTEGER NOT NULL,
        PRIMARY KEY(chat_id, user_id)
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS web_verifications (
        challenge TEXT PRIMARY KEY,
        chat_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('request','direct')),
        session_id INTEGER,
        expires_at INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending'
    )""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_web_verify_user ON web_verifications(chat_id,user_id,kind)")
    c.execute("""CREATE TABLE IF NOT EXISTS verification_cooldowns (
        chat_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        until_ts INTEGER NOT NULL,
        PRIMARY KEY(chat_id,user_id)
    )""")
    if "text_only" not in {row[1] for row in c.execute("PRAGMA table_info(member_observation)")}:
        c.execute("ALTER TABLE member_observation ADD COLUMN text_only INTEGER NOT NULL DEFAULT 0")
    if "resume_at" not in {row[1] for row in c.execute("PRAGMA table_info(member_observation)")}:
        c.execute("ALTER TABLE member_observation ADD COLUMN resume_at INTEGER NOT NULL DEFAULT 0")
    c.execute("CREATE INDEX IF NOT EXISTS idx_observation_resume ON member_observation(resume_at) WHERE resume_at > 0")
    # Add columns to existing SQLite installations without resetting data.
    for table in ("verification_sessions", "join_requests", "direct_join_verifications"):
        columns = {row[1] for row in c.execute(f"PRAGMA table_info({table})")}
        if "verify_mode" not in columns:
            c.execute(f"ALTER TABLE {table} ADD COLUMN verify_mode TEXT NOT NULL DEFAULT 'math'")
    columns = {row[1] for row in c.execute("PRAGMA table_info(verification_sessions)")}
    if "attempts" not in columns:
        c.execute("ALTER TABLE verification_sessions ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
    c.execute("""CREATE TABLE IF NOT EXISTS audit_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, created_at INTEGER NOT NULL,
        category TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
        target TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT ''
    )""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(created_at)")
    conn.commit()
    conn.close()

def _init_default_keywords(c):
    defaults = [
        "博彩", "彩票", "投注", "兼职", "日赚", "月入", "刷单", "加微信", "加QQ", "qq号", "微信号",
        "推广", "引流", "代理", "包赚", "稳赚", "暴利", "杀猪盘", "资金盘", "空投", "薅羊毛",
        "casino", "bet", "gambling", "earn money", "make money fast", "investment opportunity",
        "porn", "sex", "dating site", "sugar daddy"
    ]
    for kw in defaults:
        c.execute("INSERT OR IGNORE INTO blocked_keywords (keyword) VALUES (?)", (kw,))

def get_setting(key: str, default="") -> str:
    """获取配置项"""
    conn = get_conn()
    c = conn.cursor()
    c.execute("SELECT value FROM settings WHERE key = ?", (key,))
    row = c.fetchone()
    conn.close()
    return row["value"] if row else default

def set_setting(key: str, value: str):
    """设置配置项"""
    conn = get_conn()
    c = conn.cursor()
    c.execute("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?, ?, datetime('now'))",
              (key, value))
    conn.commit()
    conn.close()

def parse_warning_decay_days(value: str) -> int:
    try:
        days = int(value)
    except (TypeError, ValueError):
        return 0
    return days if 0 < days <= 36500 else 0


def _apply_warning_decay(conn, user_id=None):
    row = conn.execute("SELECT value FROM settings WHERE key = 'warning_decay_days'").fetchone()
    days = parse_warning_decay_days(row["value"]) if row else 0
    if not days:
        return

    period = days * 86400
    sql = """
        UPDATE users
        SET warning_count = MAX(0, warning_count - (CAST(strftime('%s', 'now') AS INTEGER)
                                                   - warning_decay_anchor) / :period),
            warning_decay_anchor = warning_decay_anchor + :period *
                ((CAST(strftime('%s', 'now') AS INTEGER) - warning_decay_anchor) / :period)
        WHERE warning_count > 0
          AND warning_decay_anchor <= CAST(strftime('%s', 'now') AS INTEGER) - :period
    """
    if user_id is not None:
        sql += " AND user_id = :user_id"
    conn.execute(sql, {"period": period, "user_id": user_id})


def decay_warnings():
    with closing(get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        _apply_warning_decay(conn)


def record_violation(user_id: int, username, chat_id: int, message_text: str, reason: str) -> int:
    with closing(get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        _apply_warning_decay(conn, user_id)
        conn.execute(
            "INSERT INTO violations (user_id, chat_id, message_text, reason) VALUES (?, ?, ?, ?)",
            (user_id, chat_id, message_text, reason),
        )
        conn.execute("""
            INSERT INTO users (user_id, username, warning_count, warning_decay_anchor)
            VALUES (?, ?, 1, CAST(strftime('%s', 'now') AS INTEGER))
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                warning_count = COALESCE(users.warning_count, 0) + 1,
                warning_decay_anchor = excluded.warning_decay_anchor
        """, (user_id, username))
        return conn.execute("SELECT warning_count FROM users WHERE user_id = ?", (user_id,)).fetchone()[0]


def is_chat_allowed(chat_id: int) -> bool:
    """检查群是否在白名单中，未设置则不限制"""
    allowed = get_setting("allowed_chat_ids", "")
    if not allowed:
        import os
        allowed = os.getenv("ALLOWED_CHAT_IDS", "")
    if not allowed:
        return True
    allowed_ids = [int(x.strip()) for x in allowed.split(",") if x.strip().lstrip("-").isdigit()]
    return chat_id in allowed_ids

def get_allowed_chats() -> list[int]:
    """获取白名单群 ID 列表"""
    allowed = get_setting("allowed_chat_ids", "")
    if not allowed:
        import os
        allowed = os.getenv("ALLOWED_CHAT_IDS", "")
    if not allowed:
        return []
    return [int(x.strip()) for x in allowed.split(",") if x.strip().lstrip("-").isdigit()]
