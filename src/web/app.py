import os
import sys
from pathlib import Path  # <--- اضافه کردن این خط برای حل مشکل Path
from flask import Flask, render_template, request, redirect, url_for, flash

# اضافه کردن ریشه پروژه به مسیر پایتون برای ایمپورت راحت‌تر
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from src.storage.central_database import CentralDatabase
from src.config_loader import load_settings

app = Flask(__name__)
app.secret_key = "jira_reminder_secret_key"

# پیدا کردن مسیرهای پروژه با استفاده از pathlib
BASE_DIR = Path(__file__).resolve().parents[2]  # بازگشت به دو پوشه عقب‌تر (ریشه پروژه)
DB_PATH = BASE_DIR / "database" / "reminders.db"
SCHEMA_PATH = BASE_DIR / "src" / "storage" / "schema.sql"

# ساخت نمونه دیتابیس با آدرس‌های اصلاح‌شده به عنوان شیء Path
db = CentralDatabase(db_path=DB_PATH, schema_path=SCHEMA_PATH)

# یوزر پیش‌فرض شما برای مدیریت در داشبورد
DEFAULT_USERNAME = "F.Radfar101799"


def get_user_id_by_username(username):
    """پیدا کردن شناسه عددی کاربر از روی نام کاربری"""
    users = db.list_users_summary()
    for u in users:
        if u["username"] == username:
            return u["user_id"]

    # در صورتی که کاربر با نام کاربری مشخص شده پیدا نشد، اولین کاربر فعال را برمی‌گرداند
    active_ids = db.list_active_user_ids()
    if active_ids:
        return active_ids[0]
    return None


@app.route("/")
def index():
    # ۱. پیدا کردن شناسه کاربر (user_id) از روی نام کاربری
    user_id = None
    users = db.list_users_summary()
    for u in users:
        if u["username"] == DEFAULT_USERNAME:
            user_id = u["user_id"]
            break

    if not user_id:
        # اگر کاربر پیدا نشد، اولین کاربر فعال دیتابیس را به عنوان پیش‌فرض بردارد
        active_ids = db.list_active_user_ids()
        if active_ids:
            user_id = active_ids[0]
        else:
            return "هیچ کاربر فعالی در دیتابیس پیدا نشد. ابتدا یک کاربر بسازید.", 404

    # ۲. لود کردن پروفایل کامل کاربر با استفاده از متد واقعی دیتابیس
    profile = db.get_user_profile(user_id)

    if not profile:
        return "پروفایل کاربر یافت نشد.", 404

    # بارگذاری لاگ‌های اجرای کارها (فقط برای همین کاربر)
    try:
        logs = db.list_execution_logs(user_id)
    except Exception:
        logs = []

    # ۳. رندر کردن قالب با پروفایل و لاگ‌ها
    return render_template("index.html", profile=profile, logs=logs)


@app.route(
    "/projects", methods=["GET", "POST"]
)  # یا هر آدرسی که برای مدیریت پروژه‌ها تعریف شده
def manage_projects():
    # پیدا کردن شناسه کاربر
    user_id = get_user_id_by_username(DEFAULT_USERNAME)
    profile = db.get_user_profile(user_id) if user_id else None
    if not user_id:
        return "هیچ کاربر فعالی در دیتابیس پیدا نشد.", 404

    # لود کردن پروفایل کاربر با متد واقعی دیتابیس
    profile = db.get_user_profile(user_id)
    if not profile:
        return "پروفایل کاربر یافت نشد.", 404

    if request.method == "POST":
        project_key = request.form.get("project_key")
        jql = request.form.get("jql")

        if project_key:
            try:
                db.add_or_update_project(
                    user_id=profile.user_id,
                    project_key=project_key,
                    jql_query=jql or None,
                    is_enabled=True,
                )
                flash(f"Project '{project_key}' added successfully!", "success")
            except Exception as e:
                flash(f"Error saving project: {e}", "error")
        else:
            flash("Please provide a project key.", "error")

        return redirect(url_for("manage_projects"))

    projects = profile.jira_projects if profile else []
    return render_template("projects.html", projects=projects)


@app.route("/projects/toggle/<project_key>")
def toggle_project(project_key):
    """فعال یا غیرفعال کردن موقت ارسال ایمیل برای یک پروژه"""
    user_id = get_user_id_by_username(DEFAULT_USERNAME)
    if not user_id:
        flash("No active user", "error")
        return redirect(url_for("manage_projects"))

    profile = db.get_user_profile(user_id)
    if profile:
        for p in profile.jira_projects:
            if p.project_key == project_key:
                db.add_or_update_project(
                    user_id=profile.user_id,
                    project_key=project_key,
                    jql_query=getattr(p, "jql_query", None),
                    is_enabled=not getattr(p, "is_enabled", True),
                )
                flash(f"Status updated for {project_key}", "success")
                break
    return redirect(url_for("manage_projects"))


@app.route("/projects/add", methods=["POST"])
def add_project_api():
    """AJAX endpoint to add a project for the default user (isolated by user_id)"""
    user_id = get_user_id_by_username(DEFAULT_USERNAME)
    if not user_id:
        return {"ok": False, "error": "no active user"}, 400

    project_key = request.form.get("project_key") or (
        request.json and request.json.get("project_key")
    )
    jql = request.form.get("jql") or (request.json and request.json.get("jql")) or ""
    if not project_key:
        return {"ok": False, "error": "missing project_key"}, 400

    try:
        db.add_or_update_project(
            user_id=user_id,
            project_key=project_key,
            jql_query=jql or None,
            is_enabled=True,
        )
        return {"ok": True, "project_key": project_key}
    except Exception as e:
        return {"ok": False, "error": str(e)}, 500


@app.route("/projects/delete/<project_key>", methods=["POST"])
def delete_project_api(project_key):
    """Soft-delete (disable) project for the default user, isolated by user_id"""
    user_id = get_user_id_by_username(DEFAULT_USERNAME)
    if not user_id:
        return {"ok": False, "error": "no active user"}, 400

    profile = db.get_user_profile(user_id)
    jql = None
    if profile:
        for p in profile.jira_projects:
            if p.project_key == project_key:
                jql = getattr(p, "jql_query", None)
                break

    try:
        # mark disabled
        db.add_or_update_project(
            user_id=user_id, project_key=project_key, jql_query=jql, is_enabled=False
        )
        return {"ok": True, "project_key": project_key}
    except Exception as e:
        return {"ok": False, "error": str(e)}, 500


if __name__ == "__main__":
    app.run(debug=True, port=5000)
