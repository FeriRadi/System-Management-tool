"""Authenticated, multi-user Flask workspace for Jira reminder filters."""
from __future__ import annotations

import os
import secrets
from functools import wraps
from pathlib import Path

from flask import Flask, flash, redirect, render_template, request, session, url_for

from src.storage.central_database import CentralDatabase

BASE_DIR = Path(__file__).resolve().parents[2]
DB_PATH = BASE_DIR / "database" / "reminders.db"
SCHEMA_PATH = BASE_DIR / "database" / "schema.sql"


def create_app(database: CentralDatabase | None = None) -> Flask:
    """Create the web application; dependency injection keeps it testable."""
    app = Flask(__name__)
    # Set FLASK_SECRET_KEY in production. The fallback is cryptographically
    # random and protects the current process, but intentionally rotates on a
    # restart so deployments cannot accidentally rely on a public default.
    app.config.update(
        SECRET_KEY=os.environ.get("FLASK_SECRET_KEY") or secrets.token_urlsafe(32),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("FLASK_SESSION_SECURE", "false").lower() == "true",
    )
    db = database or CentralDatabase(DB_PATH, SCHEMA_PATH)
    db.initialize_schema()
    app.extensions["central_database"] = db

    def login_required(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if "user_id" not in session:
                flash("برای ادامه ابتدا وارد حساب کاربری شوید.", "warning")
                return redirect(url_for("login", next=request.url))
            return view(*args, **kwargs)
        return wrapped

    @app.before_request
    def require_authenticated_session():
        if request.endpoint in {"login", "static"} or request.endpoint is None:
            return None
        if "user_id" not in session:
            return redirect(url_for("login", next=request.url))
        return None

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if session.get("user_id"):
            return redirect(url_for("my_filters"))
        if request.method == "POST":
            username = (request.form.get("username") or "").strip()
            password = request.form.get("password") or ""
            user = db.verify_user_credentials(username, password)
            if user is None:
                flash("نام کاربری یا رمز عبور صحیح نیست.", "danger")
            else:
                session.clear()
                session.update(user_id=user["id"], username=user["username"], email=user["email"])
                destination = request.args.get("next")
                # Only accept local destinations to prevent open redirects.
                if not destination or not destination.startswith("/") or destination.startswith("//"):
                    destination = url_for("my_filters")
                return redirect(destination)
        return render_template("login.html")

    @app.route("/logout")
    def logout():
        session.clear()
        flash("با موفقیت خارج شدید.", "success")
        return redirect(url_for("login"))

    @app.route("/")
    @login_required
    def index():
        return redirect(url_for("my_filters"))

    @app.route("/my-filters", methods=["GET", "POST"])
    @login_required
    def my_filters():
        user_id = int(session["user_id"])
        if request.method == "POST":
            project_name = (request.form.get("project_name") or "").strip()
            project_key = (request.form.get("project_key") or "").strip()
            jql_query = (request.form.get("jql_query") or "").strip()
            if not all((project_name, project_key, jql_query)):
                flash("نام پروژه، کلید پروژه و عبارت JQL الزامی هستند.", "danger")
            else:
                try:
                    db.add_user_filter(user_id, project_name, project_key, jql_query)
                    flash("رهگیر جدید با موفقیت ذخیره شد.", "success")
                    return redirect(url_for("my_filters"))
                except Exception:
                    app.logger.exception("Could not add filter for user_id=%s", user_id)
                    flash("ذخیره‌سازی رهگیر با خطا مواجه شد.", "danger")
        return render_template("filters.html", filters=db.get_user_filters(user_id))

    return app


app = create_app()

if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG", "false").lower() == "true", port=5000)
