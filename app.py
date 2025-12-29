# app.py (patched to accept max_workers and set sane defaults)
import os
from flask import Flask, request, jsonify, render_template, g, redirect, url_for
import sqlite3
from joblib import load
import datetime
import sys
from crawler import SiteScanner

DB_PATH = "bugs.db"
MODELS_DIR = "models"

app = Flask(__name__, template_folder="templates")

def safe_load_model(path):
    if not os.path.exists(path):
        print(f"ERROR: Required model not found: {path}", file=sys.stderr)
        print("Run: python train.py", file=sys.stderr)
        raise SystemExit(1)
    return load(path)

# lazy-load models to allow train.py to run before app is started
type_model = safe_load_model(os.path.join(MODELS_DIR, "type_model.joblib"))
severity_model = safe_load_model(os.path.join(MODELS_DIR, "severity_model.joblib"))
priority_model = safe_load_model(os.path.join(MODELS_DIR, "priority_model.joblib"))

def get_db():
    db = getattr(g, "_database", None)
    if db is None:
        db = g._database = sqlite3.connect(DB_PATH)
        db.row_factory = sqlite3.Row
    return db

def init_db():
    db = get_db()
    db.execute("""
    CREATE TABLE IF NOT EXISTS bugs(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT,
        description TEXT,
        source_url TEXT,
        detected_url TEXT,
        predicted_type TEXT,
        predicted_severity TEXT,
        predicted_priority TEXT,
        confidence REAL,
        created_at TEXT
    )
    """)
    db.commit()

@app.teardown_appcontext
def close_connection(e):
    db = getattr(g, "_database", None)
    if db is not None:
        db.close()

@app.route("/")
def index():
    return render_template("index.html")

def make_issue_text(issue):
    itype = issue.get("type","Unknown")
    url = issue.get("url","" )
    detail = issue.get("detail","" )
    title = f"{itype} detected at {url}"
    desc = f"Type: {itype}\nURL: {url}\nDetail: {detail}"
    return title, desc

def classify_issue(text):
    p_type = type_model.predict([text])[0]
    p_sev = severity_model.predict([text])[0]
    p_pri = priority_model.predict([text])[0]
    try:
        conf = float(max(type_model.predict_proba([text])[0]))
    except Exception:
        conf = 0.0
    return str(p_type), str(p_sev), str(p_pri), conf

def parse_bool_like(value, default=False):
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    s = str(value).strip().lower()
    return s in ("1","true","yes","on")

def parse_int_like(value, default, min_val=1, max_val=1000):
    try:
        v = int(value)
        if v < min_val:
            return min_val
        if v > max_val:
            return max_val
        return v
    except Exception:
        return default

@app.route("/scan", methods=["POST"])
def scan_site():
    data = request.json or request.form
    url = data.get("url")
    if not url:
        return jsonify({"error":"Please provide url"}), 400

    # defaults tuned for large sites (fast but polite)
    default_max_pages = 10
    default_max_workers = 10

    max_pages = parse_int_like(data.get("max_pages"), default_max_pages, min_val=1, max_val=500)
    max_workers = parse_int_like(data.get("max_workers"), default_max_workers, min_val=1, max_val=50)
    use_selenium = parse_bool_like(data.get("selenium", False))

    scanner = SiteScanner(url, max_pages=max_pages, use_selenium=use_selenium, max_workers=max_workers)
    try:
        issues = scanner.scan()
    except Exception as e:
        return jsonify({"error":"Scanner failed", "detail": str(e)}), 500

    results = []
    for it in issues:
        title, desc = make_issue_text(it)
        p_type, p_sev, p_pri, conf = classify_issue(desc)
        db = get_db()
        db.execute(
            """INSERT INTO bugs(title,description,source_url,detected_url,predicted_type,predicted_severity,predicted_priority,confidence,created_at)
               VALUES(?,?,?,?,?,?,?,?,?)""" ,
            (title, desc, url, it.get("url"), p_type, p_sev, p_pri, conf, datetime.datetime.utcnow().isoformat())
        )
        db.commit()
        results.append({
            "title": title,
            "description": desc,
            "detected_url": it.get("url"),
            "raw_issue": it,
            "predicted_type": p_type,
            "predicted_severity": p_sev,
            "predicted_priority": p_pri,
            "confidence": conf
        })

    return jsonify({"scanned_from": url, "num_issues": len(results), "issues": results})

@app.route("/api/bugs")
def list_bugs():
    cur = get_db().execute("SELECT * FROM bugs ORDER BY created_at DESC LIMIT 500")
    return jsonify([dict(r) for r in cur.fetchall()])

if __name__ == "__main__":
    with app.app_context():
        init_db()
    app.run(host="0.0.0.0", port=5000, debug=True)
