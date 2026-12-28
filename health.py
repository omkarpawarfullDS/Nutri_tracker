from flask import Blueprint, render_template, request, redirect, url_for, session, jsonify, flash
from werkzeug.security import generate_password_hash, check_password_hash
from datetime import datetime, date, timedelta
import calendar
import pytz
import sqlite3
import os
import functools
import json
import requests
import anthropic

# Always use EST for "today"
EST = pytz.timezone('US/Eastern')

def today_est():
    return datetime.now(EST).strftime('%Y-%m-%d')

def now_est():
    return datetime.now(EST).strftime('%Y-%m-%d %H:%M:%S')

health_bp = Blueprint('health', __name__, url_prefix='/health', template_folder='templates')

DB_PATH = os.path.join(os.path.dirname(__file__), 'health.db')

DEFAULT_EXERCISES = [
    ('Barbell Bench Press', 'Chest'),
    ('Back Squat', 'Legs'),
    ('Deadlift', 'Back'),
    ('Overhead Press', 'Shoulders'),
    ('Barbell Row', 'Back'),
    ('Lat Pulldown', 'Back'),
    ('Romanian Deadlift', 'Hamstrings'),
]

DEFAULT_CHECKLIST = [
    ('Log body weight', 'Body'),
    ('Hit protein target', 'Nutrition'),
    ('Drink 3L water', 'Hydration'),
    ('Take vitamins / creatine', 'Supplements'),
]

# ── DB helper ────────────────────────────────────────────────────────────────

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn

# ── Schema migration (safe to run repeatedly) ────────────────────────────────

def migrate_db():
    conn = sqlite3.connect(DB_PATH)
    try:
        for table in ('h_food_items', 'h_saved_meal_items', 'h_targets'):
            cols = [r[1] for r in conn.execute(f'PRAGMA table_info({table})').fetchall()]
            if cols and 'sugar' not in cols:
                conn.execute(f'ALTER TABLE {table} ADD COLUMN sugar REAL DEFAULT 0')

        conn.executescript('''
            CREATE TABLE IF NOT EXISTS h_exercises (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                muscle_group TEXT DEFAULT '',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, name)
            );
            CREATE TABLE IF NOT EXISTS h_exercise_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                exercise_id INTEGER NOT NULL,
                weight REAL NOT NULL,
                reps INTEGER NOT NULL,
                unit TEXT DEFAULT 'lbs',
                notes TEXT DEFAULT '',
                logged_on TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (exercise_id) REFERENCES h_exercises(id)
            );
            CREATE INDEX IF NOT EXISTS idx_h_exercises_user_name
                ON h_exercises(user_id, name);
            CREATE INDEX IF NOT EXISTS idx_h_exercise_logs_user_ex
                ON h_exercise_logs(user_id, exercise_id, weight DESC, reps DESC);

            CREATE TABLE IF NOT EXISTS h_checklist_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                category TEXT DEFAULT 'Daily',
                is_active INTEGER DEFAULT 1,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS h_checklist_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                item_id INTEGER NOT NULL,
                log_date TEXT NOT NULL,
                completed INTEGER DEFAULT 0,
                completed_at TEXT,
                UNIQUE(user_id, item_id, log_date),
                FOREIGN KEY (item_id) REFERENCES h_checklist_items(id)
            );
        ''')
        conn.commit()
    finally:
        conn.close()

migrate_db()

# ── Auth decorator ───────────────────────────────────────────────────────────

def login_required(f):
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        if 'health_user_id' not in session:
            return redirect(url_for('health.login'))
        return f(*args, **kwargs)
    return decorated

# ── Auth routes ──────────────────────────────────────────────────────────────

@health_bp.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        username = request.form['username'].strip()
        password = request.form['password']
        if not username or not password:
            flash('Please fill in all fields.', 'error')
            return render_template('health_register.html')
        db = get_db()
        existing = db.execute('SELECT id FROM h_users WHERE username = ?', (username,)).fetchone()
        if existing:
            flash('Username already taken.', 'error')
            db.close()
            return render_template('health_register.html')
        db.execute(
            'INSERT INTO h_users (username, password_hash) VALUES (?, ?)',
            (username, generate_password_hash(password))
        )
        db.commit()
        db.close()
        flash('Account created! Please log in.', 'success')
        return redirect(url_for('health.login'))
    return render_template('health_register.html')


@health_bp.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form['username'].strip()
        password = request.form['password']
        db = get_db()
        user = db.execute('SELECT * FROM h_users WHERE username = ?', (username,)).fetchone()
        db.close()
        if user and check_password_hash(user['password_hash'], password):
            session['health_user_id'] = user['id']
            session['health_username'] = user['username']
            return redirect(url_for('health.dashboard'))
        flash('Invalid username or password.', 'error')
    return render_template('health_login.html')


@health_bp.route('/logout')
def logout():
    session.pop('health_user_id', None)
    session.pop('health_username', None)
    return redirect(url_for('health.login'))

# ── Checklist helper ─────────────────────────────────────────────────────────

def _get_checklist_state(db, user_id, log_date):
    cnt = db.execute(
        'SELECT COUNT(*) AS cnt FROM h_checklist_items WHERE user_id = ?',
        (user_id,)
    ).fetchone()['cnt']
    if cnt == 0:
        db.executemany(
            'INSERT INTO h_checklist_items (user_id, title, category) VALUES (?, ?, ?)',
            [(user_id, title, cat) for title, cat in DEFAULT_CHECKLIST],
        )
        db.commit()

    items = db.execute(
        '''
        SELECT i.id, i.title, i.category, COALESCE(l.completed, 0) AS completed
        FROM h_checklist_items i
        LEFT JOIN h_checklist_logs l
          ON l.item_id = i.id AND l.user_id = i.user_id AND l.log_date = ?
        WHERE i.user_id = ? AND i.is_active = 1
        ORDER BY i.id ASC
        ''',
        (log_date, user_id),
    ).fetchall()
    total = len(items)
    done = sum(1 for it in items if it['completed'])
    return items, done, total

# ── Dashboard ────────────────────────────────────────────────────────────────

@health_bp.route('/')
@login_required
def dashboard():
    user_id = session['health_user_id']
    today = today_est()
    db = get_db()

    daily = db.execute(
        'SELECT * FROM h_daily_logs WHERE user_id=? AND log_date=?', (user_id, today)
    ).fetchone()

    targets_workout = db.execute(
        'SELECT * FROM h_targets WHERE user_id=? AND day_type="workout"', (user_id,)
    ).fetchone()
    targets_rest = db.execute(
        'SELECT * FROM h_targets WHERE user_id=? AND day_type="rest"', (user_id,)
    ).fetchone()

    meals = {}
    meal_foods = {}
    meal_totals = {}
    if daily:
        rows = db.execute(
            'SELECT * FROM h_meals WHERE daily_log_id=?', (daily['id'],)
        ).fetchall()
        for m in rows:
            meals[m['meal_name']] = m
            foods = db.execute(
                'SELECT * FROM h_food_items WHERE meal_id=?', (m['id'],)
            ).fetchall()
            meal_foods[m['meal_name']] = foods
            meal_totals[m['meal_name']] = {
                'calories': sum(f['calories'] or 0 for f in foods),
                'protein':  sum(f['protein']  or 0 for f in foods),
                'carbs':    sum(f['carbs']    or 0 for f in foods),
                'fat':      sum(f['fat']       or 0 for f in foods),
                'sugar':    sum(f['sugar']     or 0 for f in foods),
            }

    all_meals = db.execute(
        '''SELECT m.meal_name,
                  SUM(fi.calories) as calories,
                  SUM(fi.protein)  as protein,
                  SUM(fi.carbs)    as carbs,
                  SUM(fi.fat)      as fat,
                  SUM(fi.sugar)    as sugar
           FROM h_meals m
           JOIN h_food_items fi ON fi.meal_id = m.id
           WHERE m.daily_log_id = ?
           GROUP BY m.meal_name''',
        (daily['id'],)
    ).fetchall() if daily else []

    grand = {'calories': 0, 'protein': 0, 'carbs': 0, 'fat': 0, 'sugar': 0}
    for m in all_meals:
        for k in grand:
            grand[k] += m[k] or 0

    saved = db.execute(
        'SELECT id, name FROM h_saved_meals WHERE user_id=? ORDER BY name ASC', (user_id,)
    ).fetchall()

    checklist_items, checklist_done, checklist_total = _get_checklist_state(db, user_id, today)

    db.close()
    meal_names = ['Breakfast', 'Lunch', 'Evening Snack', 'Dinner']
    day_type = daily['day_type'] if daily else 'workout'
    targets = targets_workout if day_type == 'workout' else targets_rest

    return render_template('health_dashboard.html',
        today=today,
        daily=daily,
        day_type=day_type,
        targets=targets,
        targets_workout=targets_workout,
        targets_rest=targets_rest,
        meals=meals,
        meal_foods=meal_foods,
        meal_totals=meal_totals,
        grand=grand,
        meal_names=meal_names,
        saved_meals=saved,
        checklist_items=checklist_items,
        checklist_done=checklist_done,
        checklist_total=checklist_total,
        username=session.get('health_username') or 'User'
    )

# ── Daily Checklist routes ───────────────────────────────────────────────────

@health_bp.route('/checklist')
@login_required
def checklist_page():
    user_id = session['health_user_id']
    today = today_est()
    db = get_db()
    items, done, total = _get_checklist_state(db, user_id, today)
    db.close()
    return render_template(
        'health_checklist.html',
        items=items,
        done=done,
        total=total,
        today=today,
        username=session.get('health_username') or 'User',
    )


@health_bp.route('/checklist/add', methods=['POST'])
@login_required
def checklist_add():
    user_id = session['health_user_id']
    title = request.form.get('title', '').strip()
    category = request.form.get('category', 'Daily').strip() or 'Daily'
    if not title:
        flash('Checklist item cannot be empty.', 'error')
        return redirect(url_for('health.checklist_page'))
    db = get_db()
    db.execute(
        'INSERT INTO h_checklist_items (user_id, title, category) VALUES (?, ?, ?)',
        (user_id, title, category),
    )
    db.commit()
    db.close()
    flash(f'Added "{title}".', 'success')
    return redirect(url_for('health.checklist_page'))


@health_bp.route('/checklist/toggle/<int:item_id>', methods=['POST'])
@login_required
def checklist_toggle(item_id):
    user_id = session['health_user_id']
    log_date = request.form.get('log_date') or today_est()
    db = get_db()
    row = db.execute(
        'SELECT completed FROM h_checklist_logs WHERE user_id=? AND item_id=? AND log_date=?',
        (user_id, item_id, log_date),
    ).fetchone()
    new_val = 0 if (row and row['completed']) else 1
    completed_at = now_est() if new_val else None
    db.execute(
        '''
        INSERT INTO h_checklist_logs (user_id, item_id, log_date, completed, completed_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(user_id, item_id, log_date)
        DO UPDATE SET completed=excluded.completed, completed_at=excluded.completed_at
        ''',
        (user_id, item_id, log_date, new_val, completed_at),
    )
    db.commit()
    db.close()
    next_url = request.form.get('next') or url_for('health.checklist_page')
    return redirect(next_url)


@health_bp.route('/checklist/<int:item_id>/delete', methods=['POST'])
@login_required
def checklist_delete(item_id):
    user_id = session['health_user_id']
    db = get_db()
    db.execute(
        'UPDATE h_checklist_items SET is_active=0 WHERE id=? AND user_id=?',
        (item_id, user_id),
    )
    db.commit()
    db.close()
    flash('Checklist item removed.', 'success')
    return redirect(url_for('health.checklist_page'))

# ── Log body stats ───────────────────────────────────────────────────────────

@health_bp.route('/log_body', methods=['POST'])
@login_required
def log_body():
    user_id = session['health_user_id']
    today = today_est()
    weight   = request.form.get('weight') or None
    waist    = request.form.get('waist') or None
    body_fat = request.form.get('body_fat') or None
    day_type = request.form.get('day_type', 'workout')

    db = get_db()
    existing = db.execute(
        'SELECT id FROM h_daily_logs WHERE user_id=? AND log_date=?', (user_id, today)
    ).fetchone()
    if existing:
        db.execute(
            'UPDATE h_daily_logs SET weight=?, waist=?, body_fat=?, day_type=? WHERE id=?',
            (weight, waist, body_fat, day_type, existing['id'])
        )
    else:
        db.execute(
            'INSERT INTO h_daily_logs (user_id, log_date, weight, waist, body_fat, day_type) VALUES (?,?,?,?,?,?)',
            (user_id, today, weight, waist, body_fat, day_type)
        )
    db.commit()
    db.close()
    flash('Body stats saved!', 'success')
    return redirect(url_for('health.dashboard'))

# ── Log meal ─────────────────────────────────────────────────────────────────

@health_bp.route('/log_meal', methods=['POST'])
@login_required
def log_meal():
    user_id  = session['health_user_id']
    today    = today_est()
    meal_name = request.form.get('meal_name')
    food_names = request.form.getlist('food_name[]')
    calories_list = request.form.getlist('calories[]')
    protein_list  = request.form.getlist('protein[]')
    carbs_list    = request.form.getlist('carbs[]')
    fat_list      = request.form.getlist('fat[]')
    sugar_list    = request.form.getlist('sugar[]')

    def num(lst, i):
        try:
            return float(lst[i] or 0)
        except (IndexError, ValueError):
            return 0.0

    db = get_db()
    daily = db.execute(
        'SELECT id FROM h_daily_logs WHERE user_id=? AND log_date=?', (user_id, today)
    ).fetchone()
    if not daily:
        db.execute(
            'INSERT INTO h_daily_logs (user_id, log_date, day_type) VALUES (?,?,?)',
            (user_id, today, 'workout')
        )
        db.commit()
        daily = db.execute(
            'SELECT id FROM h_daily_logs WHERE user_id=? AND log_date=?', (user_id, today)
        ).fetchone()

    meal = db.execute(
        'SELECT id FROM h_meals WHERE daily_log_id=? AND meal_name=?',
        (daily['id'], meal_name)
    ).fetchone()
    if meal:
        db.execute('DELETE FROM h_food_items WHERE meal_id=?', (meal['id'],))
        meal_id = meal['id']
    else:
        cur = db.execute(
            'INSERT INTO h_meals (daily_log_id, meal_name) VALUES (?,?)',
            (daily['id'], meal_name)
        )
        meal_id = cur.lastrowid

    for i, name in enumerate(food_names):
        if not name.strip():
            continue
        db.execute(
            'INSERT INTO h_food_items (meal_id, food_name, calories, protein, carbs, fat, sugar) VALUES (?,?,?,?,?,?,?)',
            (meal_id, name.strip(),
             num(calories_list, i),
             num(protein_list, i),
             num(carbs_list, i),
             num(fat_list, i),
             num(sugar_list, i))
        )
    db.commit()
    db.close()
    flash(f'{meal_name} logged!', 'success')
    return redirect(url_for('health.dashboard'))

# ── Save targets ─────────────────────────────────────────────────────────────

@health_bp.route('/save_targets', methods=['POST'])
@login_required
def save_targets():
    user_id  = session['health_user_id']
    day_type = request.form.get('day_type')
    fields   = ['calories', 'protein', 'carbs', 'fat', 'sugar']
    vals     = {f: float(request.form.get(f) or 0) for f in fields}

    db = get_db()
    existing = db.execute(
        'SELECT id FROM h_targets WHERE user_id=? AND day_type=?', (user_id, day_type)
    ).fetchone()
    if existing:
        db.execute(
            'UPDATE h_targets SET calories=?, protein=?, carbs=?, fat=?, sugar=? WHERE id=?',
            (vals['calories'], vals['protein'], vals['carbs'], vals['fat'], vals['sugar'], existing['id'])
        )
    else:
        db.execute(
            'INSERT INTO h_targets (user_id, day_type, calories, protein, carbs, fat, sugar) VALUES (?,?,?,?,?,?,?)',
            (user_id, day_type, vals['calories'], vals['protein'], vals['carbs'], vals['fat'], vals['sugar'])
        )
    db.commit()
    db.close()
    flash(f'{day_type.title()} day targets saved!', 'success')
    return redirect(url_for('health.dashboard'))

# ── Saved meals API ──────────────────────────────────────────────────────────

@health_bp.route('/saved_meals')
@login_required
def saved_meals():
    user_id = session['health_user_id']
    db = get_db()
    meals = db.execute(
        'SELECT * FROM h_saved_meals WHERE user_id=? ORDER BY name ASC', (user_id,)
    ).fetchall()
    result = []
    for m in meals:
        items = db.execute(
            'SELECT * FROM h_saved_meal_items WHERE saved_meal_id=?', (m['id'],)
        ).fetchall()
        result.append({
            'id': m['id'], 'name': m['name'],
            'items': [dict(i) for i in items]
        })
    db.close()
    return jsonify(result)


@health_bp.route('/save_meal_template', methods=['POST'])
@login_required
def save_meal_template():
    user_id   = session['health_user_id']
    data      = request.get_json()
    name      = (data.get('name') or '').strip()
    items     = data.get('items', [])
    if not name:
        return jsonify({'error': 'Name required'}), 400
    db = get_db()
    existing = db.execute(
        'SELECT id FROM h_saved_meals WHERE user_id=? AND name=?', (user_id, name)
    ).fetchone()
    if existing:
        db.execute('DELETE FROM h_saved_meal_items WHERE saved_meal_id=?', (existing['id'],))
        saved_id = existing['id']
    else:
        cur = db.execute(
            'INSERT INTO h_saved_meals (user_id, name) VALUES (?,?)', (user_id, name)
        )
        saved_id = cur.lastrowid
    for it in items:
        if not (it.get('food_name') or '').strip():
            continue
        db.execute(
            'INSERT INTO h_saved_meal_items (saved_meal_id, food_name, calories, protein, carbs, fat, sugar) VALUES (?,?,?,?,?,?,?)',
            (saved_id, it['food_name'].strip(),
             float(it.get('calories') or 0), float(it.get('protein') or 0),
             float(it.get('carbs') or 0),    float(it.get('fat') or 0),
             float(it.get('sugar') or 0))
        )
    db.commit()
    db.close()
    return jsonify({'ok': True, 'name': name})


@health_bp.route('/delete_meal_template/<int:meal_id>', methods=['POST'])
@login_required
def delete_meal_template(meal_id):
    user_id = session['health_user_id']
    db = get_db()
    db.execute('DELETE FROM h_saved_meals WHERE id=? AND user_id=?', (meal_id, user_id))
    db.commit()
    db.close()
    return jsonify({'ok': True})

# ── History ──────────────────────────────────────────────────────────────────

@health_bp.route('/history')
@login_required
def history():
    user_id = session['health_user_id']
    db = get_db()
    logs = db.execute(
        'SELECT * FROM h_daily_logs WHERE user_id=? ORDER BY log_date DESC LIMIT 30',
        (user_id,)
    ).fetchall()
    log_data = []
    for log in logs:
        totals = db.execute(
            '''SELECT SUM(fi.calories) as calories, SUM(fi.protein) as protein,
                      SUM(fi.carbs) as carbs, SUM(fi.fat) as fat,
                      SUM(fi.sugar) as sugar
               FROM h_meals m JOIN h_food_items fi ON fi.meal_id=m.id
               WHERE m.daily_log_id=?''', (log['id'],)
        ).fetchone()
        log_data.append({'log': log, 'totals': totals})
    db.close()
    return render_template('health_history.html', log_data=log_data, username=session.get('health_username') or 'User')

# ── Trends ───────────────────────────────────────────────────────────────────

@health_bp.route('/trends')
@login_required
def trends():
    user_id = session['health_user_id']
    view = request.args.get('view', 'week')
    if view not in ('week', 'month', 'year'):
        view = 'week'
    try:
        offset = max(0, int(request.args.get('offset', 0)))
    except ValueError:
        offset = 0

    today = datetime.now(EST).date()

    if view == 'week':
        start = today - timedelta(days=today.weekday()) - timedelta(weeks=offset)
        end = start + timedelta(days=6)
        period_label = f"{start:%b} {start.day} – {end:%b} {end.day}, {end.year}"
    elif view == 'month':
        y, m = today.year, today.month - offset
        while m <= 0:
            m += 12
            y -= 1
        start = date(y, m, 1)
        end = date(y, m, calendar.monthrange(y, m)[1])
        period_label = f"{start:%B %Y}"
    else:
        y = today.year - offset
        start, end = date(y, 1, 1), date(y, 12, 31)
        period_label = str(y)

    plot_end = min(end, today)

    db = get_db()
    rows = db.execute(
        '''SELECT log_date, weight, waist, body_fat FROM h_daily_logs
           WHERE user_id=? AND log_date BETWEEN ? AND ? ORDER BY log_date ASC''',
        (user_id, start.isoformat(), end.isoformat())
    ).fetchall()
    earliest = db.execute(
        'SELECT MIN(log_date) AS d FROM h_daily_logs WHERE user_id=?', (user_id,)
    ).fetchone()['d']
    db.close()

    by_date = {r['log_date']: r for r in rows}
    dates, weights, waists, body_fats = [], [], [], []
    d = start
    while d <= plot_end:
        r = by_date.get(d.isoformat())
        dates.append(f"{d:%b} {d.day}")
        weights.append(r['weight'] if r else None)
        waists.append(r['waist'] if r else None)
        body_fats.append(r['body_fat'] if r else None)
        d += timedelta(days=1)

    has_data = any(v is not None for v in weights + waists + body_fats)
    has_prev = bool(earliest) and earliest < start.isoformat()

    return render_template('health_trends.html',
        dates=dates, weights=weights, waists=waists, body_fats=body_fats,
        view=view, offset=offset, period_label=period_label,
        has_data=has_data, has_prev=has_prev,
        username=session.get('health_username') or 'User')

# ── Exercise Max Weight & Reps Logger ────────────────────────────────────────

def _seed_exercises_for_user(db, user_id):
    cnt = db.execute(
        'SELECT COUNT(*) AS cnt FROM h_exercises WHERE user_id = ?',
        (user_id,)
    ).fetchone()['cnt']
    if cnt == 0:
        db.executemany(
            'INSERT OR IGNORE INTO h_exercises (user_id, name, muscle_group) VALUES (?, ?, ?)',
            [(user_id, name, group) for name, group in DEFAULT_EXERCISES],
        )
        db.commit()


def _get_or_create_exercise(db, user_id, name, muscle_group=''):
    clean_name = ' '.join(name.strip().split())
    row = db.execute(
        'SELECT id FROM h_exercises WHERE user_id = ? AND LOWER(name) = LOWER(?)',
        (user_id, clean_name),
    ).fetchone()
    if row:
        return row['id']
    cur = db.execute(
        'INSERT INTO h_exercises (user_id, name, muscle_group) VALUES (?, ?, ?)',
        (user_id, clean_name, muscle_group.strip()),
    )
    return cur.lastrowid


@health_bp.route('/lifts')
@login_required
def lifts_page():
    user_id = session['health_user_id']
    query = request.args.get('q', '').strip()
    db = get_db()
    _seed_exercises_for_user(db, user_id)

    exercises = db.execute(
        '''
        SELECT e.id, e.name, e.muscle_group,
               MAX(l.weight) AS max_weight,
               (
                   SELECT l2.reps FROM h_exercise_logs l2
                   WHERE l2.user_id = e.user_id AND l2.exercise_id = e.id
                   ORDER BY l2.weight DESC, l2.reps DESC, l2.id DESC
                   LIMIT 1
               ) AS max_weight_reps,
               MAX(CASE WHEN l.reps = 1 THEN l.weight ELSE l.weight * (1.0 + l.reps / 30.0) END) AS est_1rm
        FROM h_exercises e
        LEFT JOIN h_exercise_logs l
            ON l.exercise_id = e.id AND l.user_id = e.user_id
        WHERE e.user_id = ?
          AND (? = '' OR LOWER(e.name) LIKE LOWER(?) OR LOWER(e.muscle_group) LIKE LOWER(?))
        GROUP BY e.id
        ORDER BY e.name ASC
        ''',
        (user_id, query, f'%{query}%', f'%{query}%'),
    ).fetchall()

    history_rows = db.execute(
        '''
        SELECT l.id, e.name AS exercise_name, l.weight, l.reps, l.unit, l.logged_on, l.notes
        FROM h_exercise_logs l
        JOIN h_exercises e ON e.id = l.exercise_id
        WHERE l.user_id = ?
          AND (? = '' OR LOWER(e.name) LIKE LOWER(?))
        ORDER BY l.logged_on DESC, l.id DESC
        LIMIT 50
        ''',
        (user_id, query, f'%{query}%'),
    ).fetchall()
    db.close()

    return render_template(
        'health_lifts.html',
        exercises=exercises,
        history=history_rows,
        query=query,
        today=today_est(),
        username=session.get('health_username') or 'User',
    )


@health_bp.route('/lifts/search')
@login_required
def lifts_search():
    user_id = session['health_user_id']
    q = request.args.get('q', '').strip()
    db = get_db()
    rows = db.execute(
        '''
        SELECT id, name, muscle_group
        FROM h_exercises
        WHERE user_id = ? AND LOWER(name) LIKE LOWER(?)
        ORDER BY name ASC
        LIMIT 15
        ''',
        (user_id, f'%{q}%'),
    ).fetchall()
    db.close()
    return jsonify([dict(r) for r in rows])


@health_bp.route('/lifts/log', methods=['POST'])
@login_required
def lifts_log():
    user_id = session['health_user_id']
    exercise_name = request.form.get('exercise_name', '').strip()
    muscle_group = request.form.get('muscle_group', '').strip()
    unit = request.form.get('unit', 'lbs').strip() or 'lbs'
    notes = request.form.get('notes', '').strip()
    logged_on = request.form.get('logged_on') or today_est()

    try:
        weight = float(request.form.get('weight', ''))
        reps = int(request.form.get('reps', ''))
    except ValueError:
        flash('Enter valid numeric values for weight and reps.', 'error')
        return redirect(url_for('health.lifts_page'))

    if not exercise_name or weight <= 0 or reps <= 0:
        flash('Exercise name, weight (> 0), and reps (> 0) are required.', 'error')
        return redirect(url_for('health.lifts_page'))

    db = get_db()
    exercise_id = _get_or_create_exercise(db, user_id, exercise_name, muscle_group)
    db.execute(
        '''
        INSERT INTO h_exercise_logs (user_id, exercise_id, weight, reps, unit, notes, logged_on)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ''',
        (user_id, exercise_id, weight, reps, unit, notes, logged_on),
    )
    db.commit()
    db.close()

    flash(f'Logged {exercise_name}: {weight:g} {unit} × {reps} reps.', 'success')
    return redirect(url_for('health.lifts_page', q=exercise_name))


@health_bp.route('/lifts/<int:log_id>/delete', methods=['POST'])
@login_required
def lifts_delete(log_id):
    user_id = session['health_user_id']
    db = get_db()
    db.execute(
        'DELETE FROM h_exercise_logs WHERE id = ? AND user_id = ?',
        (log_id, user_id),
    )
    db.commit()
    db.close()
    flash('Lift entry deleted.', 'success')
    return redirect(url_for('health.lifts_page'))

# ── AI Nutrition Lookup ───────────────────────────────────────────────────────

@health_bp.route('/nutrition_lookup', methods=['POST'])
@login_required
def nutrition_lookup():
    data  = request.get_json()
    query = (data.get('query') or '').strip()
    if not query:
        return jsonify({'error': 'No food query provided'}), 400

    tavily_key    = os.environ.get('TAVILY_API_KEY')
    anthropic_key = os.environ.get('ANTHROPIC_API_KEY')
    if not tavily_key or not anthropic_key:
        return jsonify({'error': 'Server configuration error: missing API keys'}), 500

    try:
        tavily_resp = requests.post(
            'https://api.tavily.com/search',
            headers={'Content-Type': 'application/json'},
            json={
                'api_key':        tavily_key,
                'query':          f'{query} nutrition facts calories protein carbs fat',
                'include_answer': True,
                'search_depth':   'basic',
                'max_results':    3,
            },
            timeout=10
        )
        tavily_resp.raise_for_status()
        tavily_data = tavily_resp.json()
    except Exception as e:
        return jsonify({'error': f'Search failed: {str(e)}'}), 502

    answer   = tavily_data.get('answer') or ''
    snippets = ' '.join(r.get('content', '') for r in tavily_data.get('results', [])[:3])
    search_context = f"{answer}\n\n{snippets}".strip()

    if not search_context:
        return jsonify({'error': 'No nutrition data found for that food'}), 404

    try:
        client = anthropic.Anthropic(api_key=anthropic_key)
        message = client.messages.create(
            model='claude-haiku-4-5-20251001',
            max_tokens=300,
            messages=[{
                'role': 'user',
                'content': f"""Extract nutrition facts from the text below for: "{query}"

Return ONLY a valid JSON object with exactly these keys — no explanation, no markdown, no extra text:
{{
  "food_name": "descriptive name with serving size",
  "calories_kcal": <number>,
  "protein_g": <number>,
  "carbs_g": <number>,
  "fat_g": <number>,
  "sugar_g": <number>
}}

"sugar_g" is total sugars in grams (not added sugars only).

All numeric values must be numbers (not strings). If a value cannot be found, use 0.

Text:
{search_context[:2000]}"""
            }]
        )
        raw = message.content[0].text.strip()

        if raw.startswith('```'):
            raw = raw.split('```')[1]
            if raw.startswith('json'):
                raw = raw[4:]
        raw = raw.strip()

        nutrition = json.loads(raw)

        required = ['food_name', 'calories_kcal', 'protein_g', 'carbs_g', 'fat_g', 'sugar_g']
        for key in required:
            if key not in nutrition:
                nutrition[key] = 0 if key != 'food_name' else query

        for key in ['calories_kcal', 'protein_g', 'carbs_g', 'fat_g', 'sugar_g']:
            try:
                nutrition[key] = round(float(str(nutrition[key]).replace('g','').replace('kcal','').strip()), 1)
            except (ValueError, TypeError):
                nutrition[key] = 0.0

        return jsonify(nutrition)

    except json.JSONDecodeError:
        return jsonify({'error': 'Could not parse nutrition data. Please enter manually.'}), 502
    except Exception as e:
        return jsonify({'error': f'Extraction failed: {str(e)}'}), 502