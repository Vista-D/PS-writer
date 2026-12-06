# -*- coding: utf-8 -*-
"""
PS 文书助手 - 本地后端服务（Flask + MySQL）

提供接口：
  POST /api/register        注册
  POST /api/login           登录
  GET  /api/me              查询当前登录状态
  POST /api/logout          退出登录
  POST /api/save            保存文书记录
  GET  /api/docs            历史记录列表
  GET  /api/docs/<id>       单条记录详情
  DELETE /api/docs/<id>     删除记录

运行：python app.py
访问：http://localhost:5000
"""

import json
import os
import re
from functools import wraps

import requests
from flask import Flask, request, session, jsonify
from werkzeug.security import generate_password_hash, check_password_hash

# 数据库驱动：云端用 PostgreSQL（psycopg2），本地用 MySQL（pymysql）
# 通过环境变量 DATABASE_URL 切换；设置了则用 PostgreSQL，否则用 MySQL
DATABASE_URL = os.environ.get('DATABASE_URL', '')
if DATABASE_URL:
    import psycopg2
    from psycopg2.extras import RealDictCursor
else:
    import pymysql
    from pymysql.cursors import DictCursor

app = Flask(__name__, static_folder='web', static_url_path='')
# 生产环境请改成随机长字符串（可用 secrets.token_hex(32) 生成）
app.secret_key = os.environ.get('PS_SECRET_KEY', 'ps-writer-local-secret-change-me-2026')

# ==================== CORS 跨域支持 ====================
# 部署到云托管后，前端(静态托管域名)与后端(云托管域名)不同源，需要允许跨域
# 前端域名，部署后替换为你的静态托管地址
ALLOWED_ORIGINS = os.environ.get('ALLOWED_ORIGINS', '').split(',')
if not any(ALLOWED_ORIGINS):
    ALLOWED_ORIGINS = [
        'http://localhost:5000',
        'https://ps-writer-d7gxnn1gne877154f-1445139323.tcloudbaseapp.com',
    ]


@app.after_request
def add_cors_headers(response):
    origin = request.headers.get('Origin', '')
    if origin in ALLOWED_ORIGINS or not ALLOWED_ORIGINS:
        response.headers['Access-Control-Allow-Origin'] = origin if origin else '*'
        response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
    return response


@app.route('/api/<path:path>', methods=['OPTIONS'])
def options_handler(path):
    return ('', 204)

# ==================== 数据库配置 ====================
# 云端 PostgreSQL（设置 DATABASE_URL 时生效），本地 MySQL（默认）
DB_CONFIG = dict(
    host=os.environ.get('DB_HOST', 'localhost'),
    port=int(os.environ.get('DB_PORT', '3306')),
    user=os.environ.get('DB_USER', 'root'),
    password=os.environ.get('DB_PASSWORD', ''),  # ← 改成你的 MySQL root 密码（空密码就留 '')
    charset='utf8mb4',
)
DB_NAME = os.environ.get('DB_NAME', 'ps_writer')

# ==================== DeepSeek AI 配置 ====================
# 必须通过环境变量 DEEPSEEK_API_KEY 配置（部署到 Render 时在环境变量中设置）
DEEPSEEK_API_KEY = os.environ.get('DEEPSEEK_API_KEY', '')
DEEPSEEK_API_URL = 'https://api.deepseek.com/v1/chat/completions'
DEEPSEEK_MODEL = 'deepseek-chat'

# ==================== SerpAPI 联网搜索配置 ====================
# 必须通过环境变量 SERPAPI_API_KEY 配置（部署到 Render 时在环境变量中设置）
SERPAPI_API_KEY = os.environ.get('SERPAPI_API_KEY', '')


def get_db():
    if DATABASE_URL:
        # PostgreSQL（云端）：注意 psycopg2 的 autocommit 不能作为连接参数，
        # 必须先 connect 再设置属性，否则会报"invalid connection option autocommit"
        conn = psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)
        conn.autocommit = True
        return conn
    # MySQL（本地）
    return pymysql.connect(
        host=DB_CONFIG['host'], port=DB_CONFIG['port'],
        user=DB_CONFIG['user'], password=DB_CONFIG['password'],
        database=DB_NAME, charset=DB_CONFIG['charset'],
        cursorclass=DictCursor, autocommit=True,
    )


# ==================== 启动时自动建库建表 ====================
def init_db():
    if not DATABASE_URL:
        # 本地 MySQL：先建库
        conn = pymysql.connect(
            host=DB_CONFIG['host'], port=DB_CONFIG['port'],
            user=DB_CONFIG['user'], password=DB_CONFIG['password'],
            charset='utf8mb4', autocommit=True,
        )
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS {DB_NAME} "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
        conn.close()

    db = get_db()
    with db.cursor() as cur:
        if DATABASE_URL:
            # PostgreSQL 建表
            cur.execute("""CREATE TABLE IF NOT EXISTS users (
                id            SERIAL PRIMARY KEY,
                username      VARCHAR(50)  NOT NULL UNIQUE,
                email         VARCHAR(100) NOT NULL UNIQUE,
                password_hash VARCHAR(255) NOT NULL,
                role          VARCHAR(20)  DEFAULT 'user',
                created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""")
            cur.execute("""CREATE TABLE IF NOT EXISTS documents (
                id                 SERIAL PRIMARY KEY,
                user_id            INT NOT NULL,
                doc_type           VARCHAR(10)  DEFAULT 'ucas',
                target_university  VARCHAR(200) DEFAULT '',
                major              VARCHAR(200) DEFAULT '',
                questions_json     TEXT,
                ps_text            TEXT,
                ai_mode            SMALLINT DEFAULT 0,
                stats_json         TEXT,
                created_at         TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at         TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )""")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_doc_user ON documents(user_id, created_at)")
        else:
            # MySQL 建表
            cur.execute("""CREATE TABLE IF NOT EXISTS users (
                id            INT AUTO_INCREMENT PRIMARY KEY,
                username      VARCHAR(50)  NOT NULL UNIQUE,
                email         VARCHAR(100) NOT NULL UNIQUE,
                password_hash VARCHAR(255) NOT NULL,
                role          VARCHAR(20)  DEFAULT 'user',
                created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            # 兼容旧表：若已存在 users 表但缺 role 字段，则补上
            cur.execute("""SELECT COUNT(*) AS n FROM information_schema.COLUMNS
                           WHERE TABLE_SCHEMA=%s AND TABLE_NAME='users' AND COLUMN_NAME='role'""", (DB_NAME,))
            has_role = cur.fetchone()['n']
            if not has_role:
                cur.execute("ALTER TABLE users ADD COLUMN role VARCHAR(20) DEFAULT 'user'")
            cur.execute("""CREATE TABLE IF NOT EXISTS documents (
                id                 INT AUTO_INCREMENT PRIMARY KEY,
                user_id            INT NOT NULL,
                doc_type           VARCHAR(10)  DEFAULT 'ucas',
                target_university  VARCHAR(200) DEFAULT '',
                major              VARCHAR(200) DEFAULT '',
                questions_json     LONGTEXT,
                ps_text            LONGTEXT,
                ai_mode            TINYINT DEFAULT 0,
                stats_json         TEXT,
                created_at         TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at         TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                INDEX idx_user (user_id, created_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
    # PostgreSQL 默认不开 autocommit，DDL 在事务中，必须 commit 才真正建表
    if DATABASE_URL:
        db.commit()
    db.close()


# ==================== 登录校验装饰器 ====================
def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if 'user_id' not in session:
            return jsonify(success=False, error='未登录'), 401
        return f(*args, **kwargs)
    return wrapper


def admin_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if 'user_id' not in session:
            return jsonify(success=False, error='未登录'), 401
        if session.get('role') != 'admin':
            return jsonify(success=False, error='需要管理员权限'), 403
        return f(*args, **kwargs)
    return wrapper


# ==================== 注册 ====================
@app.route('/api/register', methods=['POST'])
def register():
    data = request.get_json(force=True)
    username = (data.get('username') or '').strip()
    email = (data.get('email') or '').strip()
    password = data.get('password') or ''

    if not (2 <= len(username) <= 20):
        return jsonify(success=False, error='用户名需 2-20 个字符')
    if '@' not in email or len(email) > 100:
        return jsonify(success=False, error='邮箱格式不正确')
    if len(password) < 6:
        return jsonify(success=False, error='密码至少 6 位')

    db = get_db()
    try:
        with db.cursor() as cur:
            if DATABASE_URL:
                cur.execute(
                    "INSERT INTO users(username, email, password_hash) VALUES(%s, %s, %s) RETURNING id",
                    (username, email, generate_password_hash(password)))
                uid = cur.fetchone()['id']
            else:
                cur.execute(
                    "INSERT INTO users(username, email, password_hash) VALUES(%s, %s, %s)",
                    (username, email, generate_password_hash(password)))
                uid = cur.lastrowid
        session.update(user_id=uid, username=username, role='user')
        return jsonify(success=True,
                       user={'id': uid, 'username': username, 'email': email, 'role': 'user'})
    except Exception as e:
        if (DATABASE_URL and isinstance(e, psycopg2.errors.UniqueViolation)) or \
           (not DATABASE_URL and isinstance(e, pymysql.err.IntegrityError)):
            return jsonify(success=False, error='用户名或邮箱已被注册')
        return jsonify(success=False, error=f'注册失败: {e}')
    finally:
        db.close()


# ==================== 登录 ====================
@app.route('/api/login', methods=['POST'])
def login():
    data = request.get_json(force=True)
    account = (data.get('account') or '').strip()
    password = data.get('password') or ''

    db = get_db()
    try:
        with db.cursor() as cur:
            cur.execute("SELECT * FROM users WHERE username=%s OR email=%s",
                        (account, account))
            user = cur.fetchone()
    finally:
        db.close()

    if not user or not check_password_hash(user['password_hash'], password):
        return jsonify(success=False, error='账号或密码错误')

    session.update(user_id=user['id'], username=user['username'], role=user['role'])
    return jsonify(success=True,
                   user={'id': user['id'], 'username': user['username'],
                         'email': user['email'], 'role': user['role']})


# ==================== 登录状态 ====================
@app.route('/api/me', methods=['GET'])
def me():
    if 'user_id' not in session:
        return jsonify(success=False, logged_in=False)
    return jsonify(success=True, logged_in=True,
                   user={'id': session['user_id'], 'username': session['username'],
                         'role': session.get('role', 'user')})


# ==================== 退出登录 ====================
@app.route('/api/logout', methods=['POST'])
def logout():
    session.clear()
    return jsonify(success=True)


# ==================== 保存文书记录 ====================
@app.route('/api/save', methods=['POST'])
@login_required
def save_doc():
    data = request.get_json(force=True)
    ps = (data.get('ps') or '').strip()
    if not ps:
        return jsonify(success=False, error='文书内容为空')

    db = get_db()
    try:
        with db.cursor() as cur:
            if DATABASE_URL:
                cur.execute("""INSERT INTO documents
                    (user_id, doc_type, target_university, major,
                     questions_json, ps_text, ai_mode, stats_json)
                    VALUES(%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                    (session['user_id'],
                     data.get('type', 'ucas'),
                     (data.get('targetUniversity') or '')[:200],
                     (data.get('major') or '')[:200],
                     json.dumps(data.get('questions', []), ensure_ascii=False),
                     ps,
                     1 if data.get('aiMode') else 0,
                     json.dumps(data.get('stats', {}), ensure_ascii=False)))
                doc_id = cur.fetchone()['id']
            else:
                cur.execute("""INSERT INTO documents
                    (user_id, doc_type, target_university, major,
                     questions_json, ps_text, ai_mode, stats_json)
                    VALUES(%s, %s, %s, %s, %s, %s, %s, %s)""",
                    (session['user_id'],
                     data.get('type', 'ucas'),
                     (data.get('targetUniversity') or '')[:200],
                     (data.get('major') or '')[:200],
                     json.dumps(data.get('questions', []), ensure_ascii=False),
                     ps,
                     1 if data.get('aiMode') else 0,
                     json.dumps(data.get('stats', {}), ensure_ascii=False)))
                doc_id = cur.lastrowid
        return jsonify(success=True, id=doc_id)
    finally:
        db.close()


# ==================== 历史记录列表 ====================
@app.route('/api/docs', methods=['GET'])
@login_required
def list_docs():
    db = get_db()
    try:
        with db.cursor() as cur:
            len_fn = 'LENGTH' if DATABASE_URL else 'CHAR_LENGTH'
            cur.execute(f"""SELECT id, doc_type, target_university, major,
                                  ai_mode, created_at,
                                  {len_fn}(ps_text) AS text_len
                           FROM documents
                           WHERE user_id=%s
                           ORDER BY created_at DESC""", (session['user_id'],))
            docs = cur.fetchall()
        for d in docs:
            d['created_at'] = d['created_at'].strftime('%Y-%m-%d %H:%M:%S')
        return jsonify(success=True, docs=docs)
    finally:
        db.close()


# ==================== 单条记录详情 ====================
@app.route('/api/docs/<int:doc_id>', methods=['GET'])
@login_required
def get_doc(doc_id):
    db = get_db()
    try:
        with db.cursor() as cur:
            cur.execute("SELECT * FROM documents WHERE id=%s AND user_id=%s",
                        (doc_id, session['user_id']))
            row = cur.fetchone()
    finally:
        db.close()

    if not row:
        return jsonify(success=False, error='记录不存在'), 404
    row['created_at'] = row['created_at'].strftime('%Y-%m-%d %H:%M:%S')
    return jsonify(success=True, doc=row)


# ==================== 删除记录 ====================
@app.route('/api/docs/<int:doc_id>', methods=['DELETE'])
@login_required
def delete_doc(doc_id):
    db = get_db()
    try:
        with db.cursor() as cur:
            cur.execute("DELETE FROM documents WHERE id=%s AND user_id=%s",
                        (doc_id, session['user_id']))
            deleted = cur.rowcount
    finally:
        db.close()
    return jsonify(success=True, deleted=deleted)


# ==================== 管理员：用户列表 ====================
@app.route('/api/admin/users', methods=['GET'])
@admin_required
def admin_users():
    db = get_db()
    try:
        with db.cursor() as cur:
            cur.execute("""SELECT u.id, u.username, u.email, u.role, u.created_at,
                                  COUNT(d.id) AS doc_count
                           FROM users u LEFT JOIN documents d ON d.user_id = u.id
                           GROUP BY u.id ORDER BY u.id""")
            users = cur.fetchall()
        for u in users:
            u['created_at'] = u['created_at'].strftime('%Y-%m-%d %H:%M:%S')
        return jsonify(success=True, users=users)
    finally:
        db.close()


# ==================== 管理员：文书列表（可按用户过滤） ====================
@app.route('/api/admin/docs', methods=['GET'])
@admin_required
def admin_docs():
    user_id = request.args.get('user_id', type=int)
    db = get_db()
    try:
        with db.cursor() as cur:
            len_fn = 'LENGTH' if DATABASE_URL else 'CHAR_LENGTH'
            if user_id:
                cur.execute(f"""SELECT d.id, d.user_id, u.username, d.doc_type,
                                      d.target_university, d.major, d.ai_mode,
                                      {len_fn}(d.ps_text) AS text_len, d.created_at
                               FROM documents d JOIN users u ON u.id=d.user_id
                               WHERE d.user_id=%s ORDER BY d.created_at DESC""", (user_id,))
            else:
                cur.execute(f"""SELECT d.id, d.user_id, u.username, d.doc_type,
                                      d.target_university, d.major, d.ai_mode,
                                      {len_fn}(d.ps_text) AS text_len, d.created_at
                               FROM documents d JOIN users u ON u.id=d.user_id
                               ORDER BY d.created_at DESC""")
            docs = cur.fetchall()
        for d in docs:
            d['created_at'] = d['created_at'].strftime('%Y-%m-%d %H:%M:%S')
        return jsonify(success=True, docs=docs)
    finally:
        db.close()


# ==================== 管理员：查看任意文书全文 ====================
@app.route('/api/admin/docs/<int:doc_id>', methods=['GET'])
@admin_required
def admin_get_doc(doc_id):
    db = get_db()
    try:
        with db.cursor() as cur:
            cur.execute("""SELECT d.*, u.username FROM documents d
                           JOIN users u ON u.id=d.user_id WHERE d.id=%s""", (doc_id,))
            row = cur.fetchone()
    finally:
        db.close()
    if not row:
        return jsonify(success=False, error='记录不存在'), 404
    row['created_at'] = row['created_at'].strftime('%Y-%m-%d %H:%M:%S')
    return jsonify(success=True, doc=row)


# ==================== 管理员：给文书评分（调用 DeepSeek） ====================
@app.route('/api/admin/score', methods=['POST'])
@admin_required
def admin_score():
    data = request.get_json(force=True)
    doc_id = data.get('doc_id')
    target_university = (data.get('targetUniversity') or '').strip()

    if not doc_id:
        return jsonify(success=False, error='缺少文书 ID')
    if not target_university:
        return jsonify(success=False, error='请填写目标大学')

    # 取出文书全文和元信息
    db = get_db()
    try:
        with db.cursor() as cur:
            cur.execute("""SELECT d.*, u.username FROM documents d
                           JOIN users u ON u.id=d.user_id WHERE d.id=%s""", (doc_id,))
            row = cur.fetchone()
    finally:
        db.close()

    if not row:
        return jsonify(success=False, error='文书不存在')
    if not row['ps_text'] or not row['ps_text'].strip():
        return jsonify(success=False, error='该文书的正文为空，无法评分')

    ps_text = row['ps_text']
    doc_type = row.get('doc_type') or 'ucas'
    major = row.get('major') or ''
    type_label = '英国 UCAS' if doc_type == 'ucas' else '香港大学'

    # 调用 DeepSeek 评分
    system_prompt = """你是一位资深大学招生官，精通 UCAS / 港校 Personal Statement 评审。

【评分前：先依据大学要求与范例判断】
在评分前，请综合下面"真实网页资料"和你掌握的知识，梳理以下信息再打分：
1. 该目标大学（及同校相关院系）官网公布的 Personal Statement / 申请文书具体要求，例如：
   - 官方建议的文书结构与篇幅（UCAS 4000 字符 / 港校词数限制）
   - 学校重视的素质（如牛津、剑桥强调学术深度与独立思考；LSE 注重理论分析能力等）
   - 该校对 UCAS 文书中"80% 学术内容"等明文要求的落实程度
2. 参考该大学往届录取文书的常见优点与招生官视角下容易扣分的地方（即优秀范文的共性标准），用这些标准来辅助判断与打分。
如果搜索到的网页资料信息不足，请基于专业类型和同类顶尖院校的通用要求给出判断，并在 match_assessment 中说明依据。

【输出要求】
请按以下固定 JSON 结构返回评分（不要输出其他任何文字）：
{
  "score": <0-100的整数>,
  "summary": "<一句话总评，不超过60字>",
  "strengths": ["优点1", "优点2", "优点3"],
  "weaknesses": ["不足1", "不足2", "不足3"],
  "suggestions": ["具体修改建议1", "建议2", "建议3"],
  "match_assessment": "<与目标大学的匹配度分析，2-3句话，需体现该校官网要求或搜索到的网页依据>"
}
评分维度参考：学术兴趣表达、经历与专业匹配度、逻辑结构、语言表达、与目标院校契合度。
只输出 JSON，不要加 markdown 代码块或说明。"""

    # ---- 用 SerpAPI 搜索目标大学的文书要求（失败则降级为仅靠模型知识）----
    web_context = ''
    search_source = 'memory'   # 'web' = 联网检索到资料 | 'memory' = 降级为模型记忆
    if SERPAPI_API_KEY:
        try:
            search_url = 'https://serpapi.com/search.json'
            search_params = {
                'engine': 'google',
                'q': f'{target_university} Personal Statement requirements application',
                'api_key': SERPAPI_API_KEY,
                'num': 5,
            }
            search_resp = requests.get(search_url, params=search_params, timeout=20)
            search_data = search_resp.json()
            organic = search_data.get('organic_results', []) or []
            if organic:
                parts = []
                import re as _re
                # 提取目标大学名的核心词（如 "University of Oxford" -> ["oxford"]）
                words = _re.sub(r'[Uu]niversity|[Cc]ollege|[Oo]f\b|the|\s+', ' ', target_university)
                uni_keywords = [w.lower() for w in words.split() if len(w) > 2]
                # 文书/申请主题词
                topic_words = ['personal statement', 'statement', 'admission', 'application',
                               'requirement', 'apply', 'writing', 'uc']
                def is_relevant(item):
                    title = (item.get('title') or '').lower()
                    snippet = (item.get('snippet') or '').lower()
                    combined = title + ' ' + snippet
                    has_uni = any(k in combined for k in uni_keywords)
                    has_topic = any(t in combined for t in topic_words)
                    # 该校相关 且 属于文书/申请主题，才算真正检索到有效资料
                    return has_uni and has_topic

                relevant = [it for it in organic[:5] if is_relevant(it)]
                for item in relevant:
                    title = item.get('title', '')
                    link = item.get('link', '')
                    snippet = item.get('snippet', '')
                    if title or snippet:
                        parts.append(f"标题：{title}\n链接：{link}\n摘要：{snippet}")
                # 只有收集到该校相关且属于申请主题的资料，才算真正检索到
                if parts:
                    web_context = '\n\n'.join(parts)
                    search_source = 'web'
        except Exception as e:
            print(f'[admin_score] SerpAPI 搜索失败，降级为模型记忆模式: {e}')

    user_prompt = f"""目标大学：{target_university}
文书类型：{type_label}
目标专业：{major or '(未填写)'}

===== 联网搜索到的该校文书要求资料 =====
{web_context if web_context else '(未获取到实时网页资料，请基于你对该校要求的掌握进行评分)'}

请依据以上网页资料和你的知识，对下面的文书进行评分。

===== 文书全文 =====

{ps_text}"""

    try:
        resp = requests.post(
            DEEPSEEK_API_URL,
            headers={
                'Authorization': f'Bearer {DEEPSEEK_API_KEY}',
                'Content-Type': 'application/json',
            },
            json={
                'model': DEEPSEEK_MODEL,
                'messages': [
                    {'role': 'system', 'content': system_prompt},
                    {'role': 'user', 'content': user_prompt},
                ],
                'temperature': 0.3,
                'max_tokens': 1500,
            },
            timeout=60,
        )
    except requests.exceptions.Timeout:
        return jsonify(success=False, error='AI 评分超时，请重试')
    except Exception as e:
        return jsonify(success=False, error=f'调用 AI 失败: {e}')

    if resp.status_code != 200:
        if resp.status_code == 401:
            return jsonify(success=False, error='API Key 无效，请检查 DEEPSEEK_API_KEY')
        return jsonify(success=False, error=f'AI 接口错误 ({resp.status_code})')

    try:
        content = resp.json()['choices'][0]['message']['content'].strip()
    except Exception:
        return jsonify(success=False, error='AI 返回内容解析失败')

    # 去掉可能的 markdown 代码块包裹，再解析 JSON
    import re
    content = re.sub(r'^```(json)?\s*|\s*```$', '', content, flags=re.MULTILINE).strip()
    try:
        result = json.loads(content)
    except Exception:
        # 找不到完整 JSON 对象时，尽力提取
        m = re.search(r'\{.*\}', content, re.DOTALL)
        if not m:
            return jsonify(success=False, error='AI 返回格式异常，无法解析')
        try:
            result = json.loads(m.group(0))
        except Exception:
            return jsonify(success=False, error='AI 返回格式异常，无法解析')

    # 规范化返回
    return jsonify(success=True, result={
        'score': result.get('score'),
        'summary': result.get('summary', ''),
        'strengths': result.get('strengths', []),
        'weaknesses': result.get('weaknesses', []),
        'suggestions': result.get('suggestions', []),
        'match_assessment': result.get('match_assessment', ''),
        'source': search_source,   # 'web' = 联网检索 | 'memory' = 模型记忆
    })


# ==================== 管理员：删除用户（连带其文书） ====================
@app.route('/api/admin/users/<int:uid>', methods=['DELETE'])
@admin_required
def admin_delete_user(uid):
    if uid == session['user_id']:
        return jsonify(success=False, error='不能删除自己的账号')
    db = get_db()
    try:
        with db.cursor() as cur:
            cur.execute("DELETE FROM users WHERE id=%s", (uid,))
            deleted = cur.rowcount
    finally:
        db.close()
    return jsonify(success=True, deleted=deleted)


# ==================== 管理员：修改用户角色 ====================
@app.route('/api/admin/users/<int:uid>/role', methods=['POST'])
@admin_required
def admin_set_role(uid):
    data = request.get_json(force=True)
    role = data.get('role')
    if role not in ('user', 'admin'):
        return jsonify(success=False, error='无效的角色')
    db = get_db()
    try:
        with db.cursor() as cur:
            cur.execute("UPDATE users SET role=%s WHERE id=%s", (role, uid))
            updated = cur.rowcount
    finally:
        db.close()
    return jsonify(success=True, updated=updated)


# ==================== 管理员：统计概览 ====================
@app.route('/api/admin/stats', methods=['GET'])
@admin_required
def admin_stats():
    db = get_db()
    try:
        with db.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM users")
            total_users = cur.fetchone()['n']
            cur.execute("SELECT COUNT(*) AS n FROM documents")
            total_docs = cur.fetchone()['n']
            cur.execute("SELECT COUNT(*) AS n FROM users WHERE role='admin'")
            admin_count = cur.fetchone()['n']
            cur.execute("SELECT COUNT(*) AS n FROM documents WHERE ai_mode=1")
            ai_docs = cur.fetchone()['n']
        return jsonify(success=True, stats={
            'total_users': total_users, 'total_docs': total_docs,
            'admin_count': admin_count, 'ai_docs': ai_docs
        })
    finally:
        db.close()


# ==================== 前端配置接口 ====================
# 前端通过此接口获取 API Key（后端从环境变量读取，避免硬编码在代码中）
@app.route('/api/config', methods=['GET'])
def get_config():
    return jsonify(success=True, config={
        'deepseekApiKey': DEEPSEEK_API_KEY,
    })


# ==================== 一次性：初始化管理员账号 ====================
# 仅在用户表无 admin 时，把最早注册的用户提升为 admin
# 调用：GET /api/_bootstrap_admin?secret=<PS_SECRET_KEY>
@app.route('/api/_bootstrap_admin', methods=['GET'])
def bootstrap_admin():
    # 简单鉴权：临时硬编码密钥（部署后再升级为 PS_SECRET_KEY）。用完可改回。
    BOOTSTRAP_SECRET = os.environ.get('BOOTSTRAP_SECRET', 'init-admin-2026')
    if request.args.get('secret') != BOOTSTRAP_SECRET:
        return jsonify(success=False, error='secret 不正确'), 403
    db = get_db()
    try:
        with db.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM users WHERE role='admin'")
            n = cur.fetchone()['n']
            if n > 0:
                return jsonify(success=True, message='已有管理员，跳过')
            cur.execute("SELECT id, username FROM users ORDER BY id LIMIT 1")
            first = cur.fetchone()
            if not first:
                return jsonify(success=False, error='还没有任何用户，请先注册一个')
            cur.execute("UPDATE users SET role='admin' WHERE id=%s", (first['id'],))
            if DATABASE_URL:
                db.commit()
        return jsonify(success=True, promoted={'id': first['id'], 'username': first['username']})
    finally:
        db.close()


# ==================== 诊断：查看数据库状态 ====================
# 用于排查数据库连接/数据问题
@app.route('/api/_db_state', methods=['GET'])
def db_state():
    out = {
        'database_url_set': bool(DATABASE_URL),
        'database_url_preview': (DATABASE_URL[:50] + '...') if DATABASE_URL else None,
        'tables': {},
        'user_count': 0,
        'admin_count': 0,
        'first_user': None,
        'all_users': []
    }
    try:
        db = get_db()
        with db.cursor() as cur:
            cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema='public' ORDER BY table_name")
            out['tables'] = [r.get('table_name') if isinstance(r, dict) else r[0] for r in cur.fetchall()]
            try:
                cur.execute("SELECT COUNT(*) AS n FROM users")
                out['user_count'] = cur.fetchone()['n']
                cur.execute("SELECT COUNT(*) AS n FROM users WHERE role='admin'")
                out['admin_count'] = cur.fetchone()['n']
                cur.execute("SELECT id, username, email, role, created_at FROM users ORDER BY id")
                rows = cur.fetchall()
                out['all_users'] = []
                for r in rows:
                    if isinstance(r, dict):
                        if 'created_at' in r and r['created_at']:
                            r['created_at'] = str(r['created_at'])
                        out['all_users'].append(r)
                    else:
                        out['all_users'].append({
                            'id': r[0], 'username': r[1], 'email': r[2],
                            'role': r[3], 'created_at': str(r[4]) if r[4] else None
                        })
                if rows:
                    first = rows[0]
                    if isinstance(first, dict):
                        out['first_user'] = {
                            'id': first['id'], 'username': first['username'],
                            'email': first.get('email'), 'role': first.get('role')
                        }
                    else:
                        out['first_user'] = {
                            'id': first[0], 'username': first[1], 'email': first[2], 'role': first[3]
                        }
            except Exception as e:
                out['users_table_error'] = str(e)
        db.close()
    except Exception as e:
        out['connection_error'] = str(e)
    return jsonify(success=True, state=out)


# ==================== 托管前端页面 ====================
@app.route('/')
def index():
    return app.send_static_file('index.html')


# ==================== 诊断：查看 API Key 加载情况 ====================
@app.route('/api/_env_check',)
def env_check():
    def mask_k(k):
        v = os.environ.get(k, '')
        if not v: return '(未设置)'
        if len(v) <= 8: return '***'
        return v[:4] + '***' + v[-4:] + f' (长度{len(v)})'
    return jsonify(success=True, env={
        'DEEPSEEK_API_KEY': mask_k('DEEPSEEK_API_KEY'),
        'SERPAPI_API_KEY': mask_k('SERPAPI_API_KEY'),
        'PS_SECRET_KEY_set': bool(os.environ.get('PS_SECRET_KEY')),
        'DATABASE_URL_set': bool(os.environ.get('DATABASE_URL')),
        'DB_NAME': os.environ.get('DB_NAME', '(默认)'),
    })


# ==================== 诊断：测试 DeepSeek API 调用 ====================
@app.route('/api/_test_deepseek',)
def test_deepseek():
    if not DEEPSEEK_API_KEY:
        return jsonify(success=False, error='DEEPSEEK_API_KEY 未配置')
    try:
        resp = requests.post(
            DEEPSEEK_API_URL,
            headers={'Authorization': f'Bearer {DEEPSEEK_API_KEY}', 'Content-Type': 'application/json'},
            json={'model': DEEPSEEK_MODEL, 'messages': [{'role': 'user', 'content': 'hi'}], 'max_tokens': 5},
            timeout=30,
        )
        return jsonify(success=True, status=resp.status_code, body=resp.text[:500])
    except Exception as e:
        return jsonify(success=False, error=str(e))


# ==================== 自动建库建表（关键） ====================
# gunicorn 加载本模块时不会执行 __main__，因此必须在这里调用 init_db()
# 确保云环境（Render）启动时自动创建 users / documents 表
INIT_DB_ERROR = ''
try:
    init_db()
    print('[init_db] 数据库表已就绪')
except Exception as _init_err:
    INIT_DB_ERROR = f'{type(_init_err).__name__}: {_init_err}'
    print(f'[init_db] 初始化跳过或失败: {INIT_DB_ERROR}')


# ==================== 数据库健康检查 ====================
@app.route('/api/health/db')
def health_db():
    """诊断接口：直接暴露数据库真实状态，便于排查登录 500"""
    info = {
        'has_database_url': bool(DATABASE_URL),
        'db_kind': 'postgresql' if DATABASE_URL else 'mysql',
        'init_error': INIT_DB_ERROR,
    }
    if DATABASE_URL:
        # 隐藏连接串中的密码
        try:
            from urllib.parse import urlsplit
            u = urlsplit(DATABASE_URL)
            info['db_host'] = u.hostname
            info['db_port'] = u.port
            info['db_name'] = (u.path or '').lstrip('/')
        except Exception:
            pass
    db = None
    try:
        db = get_db()
        info['connect_ok'] = True
        try:
            with db.cursor() as cur:
                cur.execute('SELECT COUNT(*) AS n FROM users')
                info['users_count'] = cur.fetchone()['n']
            info['table_ok'] = True
        except Exception as te:
            info['table_ok'] = False
            info['table_error'] = f'{type(te).__name__}: {te}'
        info.update(ok=info.get('table_ok', False),
                    message='数据库连接正常' if info.get('table_ok') else '数据库可连接，但 users 表不可用')
        return jsonify(success=True, **info)
    except Exception as e:
        info.update(ok=False, connect_ok=False,
                    message=f'数据库连接失败: {type(e).__name__}: {e}')
        return jsonify(success=False, **info), 503
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:
                pass


# ==================== 全局异常 → JSON ====================
@app.errorhandler(Exception)
def _handle_uncaught(e):
    """把未捕获异常统一成 JSON，避免前端拿到 HTML 错误页后误判为『连不上服务器』"""
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return e
    if DATABASE_URL and isinstance(e, psycopg2.OperationalError):
        return jsonify(success=False,
                       error='数据库连接失败：云端数据库不可用（可能已过期或被删除）'), 503
    return jsonify(success=False, error=f'服务器内部错误：{type(e).__name__}: {e}'), 500


if __name__ == '__main__':
    print('本机访问:   http://localhost:5000')
    # 打印局域网地址，供同网段设备访问
    try:
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        lan_ip = s.getsockname()[0]
        s.close()
        print(f'局域网访问: http://{lan_ip}:5000  (需放行防火墙 5000 端口)')
    except Exception:
        pass
    app.run(host='0.0.0.0', port=5000, debug=True)
