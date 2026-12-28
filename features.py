"""Reports, team, account, platform administration, notifications and scheduled follow-ups."""
from __future__ import annotations

import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

from fastapi import Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from app import (
    APP_BASE_URL, add_activity, app, check_csrf, db, encrypt_secret, flash, get_workspace_lead, hash_password,
    iso_now, mail_config, month_start, month_usage, notification_counts, parse_dt, plan_label, platform_settings,
    redirect, render, require_auth, require_owner, send_workspace_email, too_many, trial_active, utcnow, verify_password,
)

EMAIL_RE = r"^[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+$"


# ---------- notifications and follow-ups ----------

@app.get("/api/notifications")
async def notifications(request: Request):
    user, workspace, response = require_auth(request)
    if response:
        return JSONResponse({"error": "signed out"}, status_code=401)
    return JSONResponse(notification_counts(workspace["id"]))


@app.post("/leads/{lead_id:int}/followup/done")
async def followup_done(request: Request, lead_id: int, csrf: str = Form(...)):
    check_csrf(request, csrf)
    user, workspace, response = require_auth(request)
    if response:
        return response
    if not trial_active(workspace):
        flash(request, "This workspace is read-only.", "error")
        return redirect(f"/leads/{lead_id}")
    lead, _ = get_workspace_lead(workspace["id"], lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    with db() as conn:
        conn.execute("UPDATE leads SET follow_up_at='',follow_up_auto=0,status=CASE WHEN status='follow_up' THEN 'analyzed' ELSE status END,updated_at=? WHERE id=? AND workspace_id=?", (iso_now(), lead_id, workspace["id"]))
        add_activity(conn, workspace["id"], lead_id, "followup_done", "Follow-up marked as done.")
    flash(request, "Follow-up marked as done.", "success")
    return redirect(f"/leads/{lead_id}")


def send_due_followups() -> None:
    with db() as conn:
        due = [dict(r) for r in conn.execute(
            "SELECT * FROM leads WHERE follow_up_auto=1 AND follow_up_at!='' AND follow_up_at<=? AND status NOT IN ('converted','closed')",
            (utcnow().isoformat(timespec="minutes"),),
        )]
    for lead in due:
        with db() as conn:
            row = conn.execute("SELECT * FROM workspaces WHERE id=?", (lead["workspace_id"],)).fetchone()
        workspace = dict(row)
        if not trial_active(workspace):
            continue
        with db() as conn:  # claim it first so it can never be sent twice
            if conn.execute("UPDATE leads SET follow_up_auto=0 WHERE id=? AND follow_up_auto=1", (lead["id"],)).rowcount != 1:
                continue
        try:
            send_workspace_email(workspace, lead["email"], f"Following up: {lead['subject'] or 'Your inquiry'}", lead["follow_up_message"])
        except Exception as exc:
            with db() as conn:
                add_activity(conn, workspace["id"], lead["id"], "followup_failed", f"Automatic follow-up was not sent: {str(exc)[:300]}")
            continue
        with db() as conn:
            conn.execute("UPDATE leads SET follow_up_at='',status=CASE WHEN status='follow_up' THEN 'replied' ELSE status END,last_contacted_at=?,updated_at=? WHERE id=?", (iso_now(), iso_now(), lead["id"]))
            add_activity(conn, workspace["id"], lead["id"], "followup_sent", f"Automatic follow-up sent to {lead['email']}.")


def scheduler_loop() -> None:
    while True:
        try:
            send_due_followups()
        except Exception as exc:  # keep running after a temporary database or network problem
            print(f"Follow-up scheduler error: {exc}")
        time.sleep(30)


@app.on_event("startup")
def start_scheduler() -> None:
    threading.Thread(target=scheduler_loop, daemon=True).start()


# ---------- reports ----------

@app.get("/reports", response_class=HTMLResponse)
async def reports(request: Request, month: str = ""):
    user, workspace, response = require_auth(request)
    if response:
        return response
    if not re.match(r"^20\d\d-(0[1-9]|1[0-2])$", month):
        month = utcnow().strftime("%Y-%m")
    with db() as conn:
        leads = [dict(r) for r in conn.execute("SELECT id,status,source,priority,intent,created_at FROM leads WHERE workspace_id=? AND substr(created_at,1,7)=?", (workspace["id"], month))]
        first_reply = dict(conn.execute(
            "SELECT lead_id,MIN(created_at) FROM activities WHERE workspace_id=? AND event_type IN ('reply_sent','auto_reply_sent') GROUP BY lead_id", (workspace["id"],)).fetchall())

    def group(key: str) -> list[tuple[str, int]]:
        counts: dict[str, int] = {}
        for lead in leads:
            counts[lead[key]] = counts.get(lead[key], 0) + 1
        return sorted(counts.items(), key=lambda item: -item[1])

    hours = [(parse_dt(first_reply[l["id"]]) - parse_dt(l["created_at"])).total_seconds() / 3600 for l in leads if l["id"] in first_reply]
    days = group("created_at")
    per_day: dict[str, int] = {}
    for stamp, count in days:
        per_day[stamp[:10]] = per_day.get(stamp[:10], 0) + count
    converted = sum(l["status"] == "converted" for l in leads)
    stats = {
        "total": len(leads),
        "replied": len(hours),
        "converted": converted,
        "rate": round(100 * converted / len(leads)) if leads else 0,
        "response": (f"{sum(hours) / len(hours):.1f} h" if hours else "—"),
    }
    return render(request, "reports.html", month=month, stats=stats, per_day=sorted(per_day.items()),
                  peak=max(per_day.values(), default=1),
                  breakdowns=[("By status", group("status")), ("By source", group("source")), ("By priority", group("priority")), ("By intent", group("intent"))])


# ---------- team and account ----------

@app.get("/team", response_class=HTMLResponse)
async def team_page(request: Request):
    user, workspace, response = require_owner(request)
    if response:
        return response
    with db() as conn:
        members = [dict(r) for r in conn.execute("SELECT id,name,email,role,active FROM users WHERE workspace_id=? ORDER BY id", (workspace["id"],))]
    return render(request, "team.html", members=members)


@app.post("/team/add")
async def team_add(request: Request, csrf: str = Form(...), name: str = Form(...), email: str = Form(...), password: str = Form(...)):
    check_csrf(request, csrf)
    user, workspace, response = require_owner(request)
    if response:
        return response
    name, email = name.strip()[:100], email.strip().lower()[:254]
    if not trial_active(workspace):
        flash(request, "This workspace is read-only.", "error")
    elif not name or not re.match(EMAIL_RE, email) or len(password) < 10:
        flash(request, "Enter a name, a valid email, and a password of at least 10 characters.", "error")
    else:
        with db() as conn:
            if conn.execute("SELECT 1 FROM users WHERE lower(email)=?", (email,)).fetchone():
                flash(request, "That email already has an account.", "error")
            else:
                conn.execute("INSERT INTO users(workspace_id,name,email,password_hash,role,created_at) VALUES(?,?,?,?,'staff',?)",
                             (workspace["id"], name, email, hash_password(password), iso_now()))
                add_activity(conn, workspace["id"], None, "team_member_added", f"{email} added.")
                flash(request, "Team member added. Give them the password privately.", "success")
    return redirect("/team")


@app.post("/team/{member_id:int}/toggle")
async def team_toggle(request: Request, member_id: int, csrf: str = Form(...)):
    check_csrf(request, csrf)
    user, workspace, response = require_owner(request)
    if response:
        return response
    with db() as conn:
        changed = conn.execute("UPDATE users SET active=1-active WHERE id=? AND workspace_id=? AND role='staff'", (member_id, workspace["id"])).rowcount
    if not changed:
        raise HTTPException(status_code=404, detail="Team member not found")
    flash(request, "Access updated.", "success")
    return redirect("/team")


@app.post("/team/{member_id:int}/password")
async def team_password(request: Request, member_id: int, csrf: str = Form(...), password: str = Form(...)):
    check_csrf(request, csrf)
    user, workspace, response = require_owner(request)
    if response:
        return response
    if len(password) < 10:
        flash(request, "Use at least 10 characters.", "error")
        return redirect("/team")
    with db() as conn:
        changed = conn.execute("UPDATE users SET password_hash=?,session_version=session_version+1 WHERE id=? AND workspace_id=? AND role='staff'",
                               (hash_password(password), member_id, workspace["id"])).rowcount
    if not changed:
        raise HTTPException(status_code=404, detail="Team member not found")
    flash(request, "Password changed.", "success")
    return redirect("/team")


@app.get("/account", response_class=HTMLResponse)
async def account_page(request: Request):
    user, workspace, response = require_auth(request)
    return response or render(request, "account.html")


@app.post("/account/password")
async def account_password(request: Request, csrf: str = Form(...), current: str = Form(...), password: str = Form(...)):
    check_csrf(request, csrf)
    user, workspace, response = require_auth(request)
    if response:
        return response
    with db() as conn:
        row = conn.execute("SELECT password_hash FROM users WHERE id=?", (user["user_id"],)).fetchone()
        if too_many(f"password:{user['user_id']}", 5, 600):
            flash(request, "Too many attempts. Wait 10 minutes.", "error")
        elif not verify_password(current, row["password_hash"]):
            flash(request, "The current password is incorrect.", "error")
        elif len(password) < 10:
            flash(request, "Use at least 10 characters.", "error")
        else:
            conn.execute("UPDATE users SET password_hash=?,session_version=session_version+1 WHERE id=?", (hash_password(password), user["user_id"]))
            request.session["sv"] = user["session_version"] + 1
            flash(request, "Password changed. Other devices were signed out.", "success")
    return redirect("/account")


# ---------- platform administration ----------

def is_local() -> bool:
    return bool(re.match(r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$", APP_BASE_URL))


def require_admin(request: Request):
    user, workspace, response = require_auth(request)
    if not response and not user["is_platform_admin"]:
        raise HTTPException(status_code=404, detail="Not found")
    return user, workspace, response


@app.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request):
    user, workspace, response = require_admin(request)
    if response:
        return response
    with db() as conn:
        companies = [dict(r) for r in conn.execute("SELECT * FROM workspaces ORDER BY id")]
        for company in companies:
            company["used"] = month_usage(conn, company["id"])
            company["users"] = conn.execute("SELECT COUNT(*) FROM users WHERE workspace_id=? AND active=1", (company["id"],)).fetchone()[0]
            owner = conn.execute("SELECT email FROM users WHERE workspace_id=? AND role='owner' ORDER BY id LIMIT 1", (company["id"],)).fetchone()
            company["owner"] = owner["email"] if owner else ""
    for company in companies:
        company["plan"] = plan_label(company)
    values = platform_settings()
    safe = {k: values.get(k, "") for k in ("openai_model", "smtp_host", "smtp_port", "smtp_username", "smtp_from_email")}
    return render(request, "admin.html", companies=companies, settings=safe, has_key=bool(values.get("openai_api_key")),
                  has_password=bool(values.get("smtp_password")), local=is_local())


@app.post("/admin/settings")
async def admin_settings(request: Request, csrf: str = Form(...), openai_api_key: str = Form(""), openai_model: str = Form(""),
                         remove_key: str = Form(""), smtp_host: str = Form(""), smtp_port: str = Form("587"),
                         smtp_username: str = Form(""), smtp_password: str = Form(""), smtp_from_email: str = Form("")):
    check_csrf(request, csrf)
    user, workspace, response = require_admin(request)
    if response:
        return response
    if not smtp_port.isdigit() or not 1 <= int(smtp_port) <= 65535:
        flash(request, "SMTP port must be between 1 and 65535.", "error")
        return redirect("/admin")
    if smtp_from_email.strip() and not re.match(EMAIL_RE, smtp_from_email.strip()):
        flash(request, "Enter a valid sender email address.", "error")
        return redirect("/admin")
    values = {"openai_model": openai_model.strip()[:100], "smtp_host": smtp_host.strip()[:255], "smtp_port": smtp_port,
              "smtp_username": smtp_username.strip()[:254], "smtp_from_email": smtp_from_email.strip()[:254]}
    if openai_api_key.strip():
        values["openai_api_key"] = encrypt_secret(openai_api_key.strip())
    if remove_key == "on":
        values["openai_api_key"] = ""
    if smtp_password.strip():
        # Gmail shows app passwords in groups separated by spaces.
        secret = smtp_password.strip()
        if "gmail" in smtp_host.lower():
            secret = secret.replace(" ", "")
        values["smtp_password"] = encrypt_secret(secret)
    with db() as conn:
        for key, value in values.items():
            conn.execute("INSERT INTO platform_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    flash(request, "Platform settings saved.", "success")
    return redirect("/admin")


@app.post("/admin/test-email")
def admin_test_email(request: Request, csrf: str = Form(...)):
    check_csrf(request, csrf)
    user, workspace, response = require_admin(request)
    if response:
        return response
    try:
        send_workspace_email({"name": "LeadNest"}, user["email"], "LeadNest test email", "Your LeadNest email settings work.")
        flash(request, f"Test email sent to {user['email']}.", "success")
    except Exception as exc:
        flash(request, f"Email was not sent: {str(exc)[:220]}", "error")
    return redirect("/admin")


@app.post("/admin/company/{company_id:int}")
async def admin_company(request: Request, company_id: int, csrf: str = Form(...), action: str = Form(...), monthly_limit: str = Form("")):
    check_csrf(request, csrf)
    user, workspace, response = require_admin(request)
    if response:
        return response
    with db() as conn:
        row = conn.execute("SELECT * FROM workspaces WHERE id=?", (company_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Company not found")
        now = utcnow()
        if action in ("month", "trial"):
            column, days = ("paid_until", 30) if action == "month" else ("trial_ends_at", 7)
            end = parse_dt(row[column])
            start = end if end and end > now else now
            conn.execute(f"UPDATE workspaces SET {column}=? WHERE id=?", ((start + timedelta(days=days)).isoformat(timespec="seconds"), company_id))
        elif action == "end_paid":
            conn.execute("UPDATE workspaces SET paid_until='' WHERE id=?", (company_id,))
        elif action == "suspend":
            conn.execute("UPDATE workspaces SET suspended=1-suspended WHERE id=?", (company_id,))
        elif action == "limit" and monthly_limit.isdigit():
            conn.execute("UPDATE workspaces SET monthly_limit=? WHERE id=?", (min(int(monthly_limit), 100000), company_id))
        else:
            flash(request, "Invalid action.", "error")
            return redirect("/admin")
        add_activity(conn, company_id, None, "plan_changed", f"Platform owner action: {action}.")
    flash(request, "Company updated.", "success")
    return redirect("/admin")


@app.post("/admin/shutdown")
async def admin_shutdown(request: Request, csrf: str = Form(...)):
    check_csrf(request, csrf)
    user, workspace, response = require_admin(request)
    if response:
        return response
    if not is_local():
        raise HTTPException(status_code=404, detail="Not found")
    threading.Timer(1.0, lambda: os._exit(0)).start()
    return HTMLResponse("<p style='font-family:sans-serif;padding:40px'>LeadNest is stopped. You can close this window.</p>")
