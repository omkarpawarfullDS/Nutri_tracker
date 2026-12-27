import os
import sqlite3
from functools import wraps

from flask import (
    Flask,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

from health import health_bp

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PORTAL_DB = os.path.join(BASE_DIR, 'portal.db')

APPS = {
    'nutri': {
        'name': 'NutriTrack',
        'description': 'Daily macros, body stats, trends, lift PRs, and AI lookup.',
        'entry_endpoint': 'health.dashboard',
        'session_key': 'health_user_id',
    },
    'algo': {
        'name': 'AlgoTrade',
        'description': 'BTC chart, signals, wallet, and trade log.',
        'entry_endpoint': 'algo_placeholder',
        'session_key': 'algo_user_id',
    },
}

app = Flask(__name__, template_folder='templates')
app.secret_key = os.environ.get('FLASK_SECRET_KEY', 'change-me-in-wsgi')
app.register_blueprint(health_bp)


def get_portal_db():
    conn = sqlite3.connect(PORTAL_DB)
    conn.row_factory = sqlite3.Row
    return conn


def init_portal_db():
    with get_portal_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS portal_users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                app_slug TEXT NOT NULL,
                username TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                UNIQUE(app_slug, username)
            )
            """
        )


init_portal_db()


def app_login_required(app_slug):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            cfg = APPS[app_slug]
            if not session.get(cfg['session_key']):
                flash(f"Please sign in to {cfg['name']}.", 'error')
                return redirect(url_for('app_login', app_slug=app_slug))
            return fn(*args, **kwargs)

        return wrapper

    return decorator


def _signed_in_map():
    return {slug: bool(session.get(cfg['session_key'])) for slug, cfg in APPS.items()}


@app.route('/')
def home():
    return render_template('portal_home.html', apps=APPS, signed_in=_signed_in_map())


@app.route('/auth/<app_slug>/login', methods=['GET', 'POST'])
def app_login(app_slug):
    cfg = APPS.get(app_slug)
    if not cfg:
        return redirect(url_for('home'))

    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        with get_portal_db() as conn:
            row = conn.execute(
                'SELECT id, password_hash FROM portal_users WHERE app_slug=? AND username=?',
                (app_slug, username),
            ).fetchone()

        if row and check_password_hash(row['password_hash'], password):
            session[cfg['session_key']] = row['id']
            if app_slug == 'nutri':
                session['health_username'] = username
            elif app_slug == 'algo':
                session['algo_username'] = username
            flash(f"Signed in to {cfg['name']}.", 'success')
            return redirect(url_for(cfg['entry_endpoint']))

        flash('Invalid username or password.', 'error')

    return render_template('portal_login.html', app_slug=app_slug, cfg=cfg, mode='login')


@app.route('/auth/<app_slug>/register', methods=['GET', 'POST'])
def app_register(app_slug):
    cfg = APPS.get(app_slug)
    if not cfg:
        return redirect(url_for('home'))

    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        if not username or not password:
            flash('Username and password are required.', 'error')
            return render_template('portal_login.html', app_slug=app_slug, cfg=cfg, mode='register')

        try:
            with get_portal_db() as conn:
                conn.execute(
                    'INSERT INTO portal_users (app_slug, username, password_hash) VALUES (?, ?, ?)',
                    (app_slug, username, generate_password_hash(password)),
                )
            flash(f"Account created for {cfg['name']}. Please sign in.", 'success')
            return redirect(url_for('app_login', app_slug=app_slug))
        except sqlite3.IntegrityError:
            flash(f"Username already exists for {cfg['name']}.", 'error')

    return render_template('portal_login.html', app_slug=app_slug, cfg=cfg, mode='register')


@app.route('/auth/<app_slug>/logout')
def app_logout(app_slug):
    cfg = APPS.get(app_slug)
    if cfg:
        session.pop(cfg['session_key'], None)
        if app_slug == 'nutri':
            session.pop('health_username', None)
        elif app_slug == 'algo':
            session.pop('algo_username', None)
        flash(f"Signed out of {cfg['name']}.", 'success')
    return redirect(url_for('home'))


@app.route('/algo')
@app_login_required('algo')
def algo_placeholder():
    return render_template('portal_home.html', apps=APPS, signed_in=_signed_in_map())


if __name__ == '__main__':
    app.run(debug=True)