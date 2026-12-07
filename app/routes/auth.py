
from flask import Blueprint, jsonify, request, current_app
from flask_jwt_extended import (
    create_access_token,
    create_refresh_token,
    get_jwt,
    get_jwt_identity,
    set_access_cookies,
    set_refresh_cookies,
    unset_jwt_cookies,
    verify_jwt_in_request,
)
from sqlalchemy import func
from datetime import datetime, timedelta, timezone
import hashlib
import re
import secrets

from app.models.password_reset_code import PasswordResetCode

from app.extensions import db, limiter
from app.models.user import User
from app.models.organization import Organization
from app.models.membership_request import MembershipRequest

auth_bp = Blueprint("auth", __name__, url_prefix="/api/auth")


def json_error(message, status_code):
    return jsonify({"error": message}), status_code


@auth_bp.get("/csrf")
def csrf_token():
    """Return the current access-cookie CSRF token to the authenticated SPA.

    The cookie is host-only for the API domain, so JavaScript on the separate
    frontend domain cannot read it directly. The frontend then sends this
    value in X-CSRF-TOKEN for protected write requests.
    """
    try:
        verify_jwt_in_request()
        token = get_jwt().get("csrf")
        if not token:
            return json_error("A valid session CSRF token is unavailable.", 401)
        return jsonify({"csrf_token": token}), 200
    except Exception:
        return json_error("Authentication required.", 401)



@auth_bp.get("/refresh")
def refresh_access_token():
    """Renew an expired access cookie using the still-valid refresh cookie."""
    try:
        verify_jwt_in_request(refresh=True, locations=["headers", "cookies"])
        identity = get_jwt_identity()
        try:
            user_id = int(identity)
        except (TypeError, ValueError):
            return json_error("Session expired. Please sign in again.", 401)

        user = db.session.get(User, user_id)
        if user is None or user.account_status not in {"active", "termination_pending"}:
            return json_error("Account is unavailable. Please sign in again.", 401)

        if (
            user.organization is not None
            and user.organization.status == "archived"
            and user.role != "Admin"
        ):
            return json_error(
                "This organization is archived. Contact its Admin before signing in again.",
                403,
            )

        access_token = create_access_token(
            identity=str(user.id),
            additional_claims={"user_id": user.id},
        )
        response = jsonify({"message": "Session refreshed.", "token": access_token})
        response.headers["Cache-Control"] = "no-store"
        set_access_cookies(response, access_token)
        return response, 200
    except Exception:
        return json_error("Session expired. Please sign in again.", 401)


@auth_bp.post("/register")
def register():
    from datetime import datetime, timezone
    import hashlib

    from app.models.audit_log import AuditLog
    from app.models.invitation import Invitation
    from app.models.notification import Notification

    data = request.get_json(silent=True) or {}
    full_name = str(data.get("full_name") or "").strip()
    email = str(data.get("email") or "").strip().lower()
    password = str(data.get("password") or "")
    role_raw = str(data.get("role") or "").strip().lower()
    role = "Staff" if role_raw in {"staff", "employee"} else role_raw.capitalize()
    organization_name = str(data.get("organization_name") or "").strip()
    organization_code = str(data.get("organization_code") or "").strip()
    phone = str(data.get("phone") or "").strip()
    invitation_token = str(data.get("invitation_token") or "").strip()
    request_message = str(data.get("message") or "").strip()
    if len(request_message) > 1000:
        return json_error("Your message must be 1,000 characters or fewer.", 400)

    if not full_name or not email or not password:
        return json_error("Full name, email, and password are required.", 400)
    if len(full_name) < 2 or len(full_name) > 120:
        return json_error("Full name must contain 2 to 120 characters.", 400)
    if len(email) > 254 or len(phone) > 30:
        return json_error("Email or phone number is too long.", 400)
    if not isinstance(data.get("accept_terms", True), bool):
        return json_error("Invalid terms acceptance value.", 400)
    if role not in {"Admin", "Supervisor", "Staff"}:
        return json_error("A valid role is required.", 400)
    if len(password) < 8:
        return json_error("Password must be at least 8 characters long.", 400)

    if User.query.filter(func.lower(User.email) == email).first():
        return json_error("An account with this email already exists.", 409)

    organization = None
    invitation = None

    if invitation_token:
        if role not in {"Supervisor", "Staff"}:
            return json_error("Invitation links can only be used for Supervisor or Staff accounts.", 400)
        token_hash = hashlib.sha256(invitation_token.encode("utf-8")).hexdigest()
        invitation = Invitation.query.filter_by(token_hash=token_hash).first()
        if invitation is None or invitation.status != "pending":
            return json_error("This invitation link is invalid, cancelled, or already used.", 400)
        expiry = invitation.expires_at
        now = datetime.now(timezone.utc)
        if expiry is not None:
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            if expiry <= now:
                return json_error("This invitation link has expired. Ask the Admin for a new link.", 410)
        if invitation.email.lower() != email:
            return json_error("Use the email address this invitation was issued to.", 400)
        if invitation.role != role:
            return json_error("Choose the role specified in this invitation.", 400)
        organization = invitation.organization
        if organization is None or organization.status != "active":
            return json_error("This organization is not accepting membership requests.", 400)
    elif role == "Admin":
        if not organization_name:
            return json_error("Organization name is required for Admin registration.", 400)
        organization = Organization.query.filter(
            func.lower(Organization.name) == organization_name.lower()
        ).first()
        if organization:
            return json_error("This organization already exists. Ask its Admin for a membership code.", 409)
        organization = Organization(name=organization_name)
        db.session.add(organization)
        db.session.flush()
    else:
        if not organization_code:
            return json_error("Organization code is required.", 400)
        organization = Organization.query.filter_by(organization_code=organization_code).first()
        if organization is None:
            return json_error("Invalid organization code.", 400)
        if organization.status != "active":
            return json_error("This organization is not accepting membership requests.", 400)

    user = User(
        full_name=full_name,
        email=email,
        phone=phone or None,
        role=role,
        organization_id=organization.id,
        account_status="active" if role == "Admin" else "pending",
        email_verified=False,
    )
    user.set_password(password)
    db.session.add(user)
    db.session.flush()

    if role != "Admin":
        membership_request = MembershipRequest(
            user_id=user.id,
            organization_id=organization.id,
            requested_role=role,
            status="pending",
            message=(request_message or ("Submitted through an Admin invitation link." if invitation else None)),
        )
        db.session.add(membership_request)
        db.session.flush()

        if invitation:
            invitation.status = "accepted"
            invitation.accepted_at = datetime.now(timezone.utc)

        db.session.add(AuditLog(
            actor_id=user.id,
            organization_id=organization.id,
            action="organization.membership_request_submitted",
            resource_type="MembershipRequest",
            resource_id=str(membership_request.id),
            details={
                "request_id": membership_request.id,
                "member_id": user.id,
                "member_name": user.full_name,
                "member_email": user.email,
                "requested_role": role,
                "invitation_id": invitation.id if invitation else None,
            },
            ip_address=request.remote_addr,
            user_agent=(request.headers.get("User-Agent", "")[:300] or None),
        ))

        admins = User.query.filter_by(
            organization_id=organization.id,
            role="Admin",
            account_status="active",
        ).all()
        for admin in admins:
            db.session.add(Notification(
                recipient_id=admin.id,
                organization_id=organization.id,
                title="New membership request",
                message=f"{user.full_name} requested to join as {role}. Review the request on the Invitations page.",
                notification_type="membership_request",
                resource_type="MembershipRequest",
                resource_id=str(membership_request.id),
            ))

    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return json_error("Registration could not be completed.", 500)

    # Registration confirmation is sent after the account and membership request
    # are committed. Email delivery must not undo a successful registration.
    account_state = "active" if role == "Admin" else "pending Admin approval"
    registration_subject = "Welcome to MECHNAR — registration successful"
    registration_text = (
        f"Hello {user.full_name},\\n\\n"
        "Your MECHNAR registration was successful.\\n"
        f"Account role: {role}\\n"
        f"Organization: {organization.name}\\n"
        f"Account status: {account_state}.\\n\\n"
        + ("You can now sign in and set up your organization." if role == "Admin"
           else "Your membership request has been sent to the organization Admin. You will be able to sign in after approval.")
        + "\\n\\nIf you did not create this account, contact MECHNAR support.\\n— MECHNAR"
    )
    registration_html = (
        "<div style='font-family:Arial,sans-serif;max-width:560px;margin:auto;color:#172033'>"
        "<h2>Welcome to MECHNAR</h2>"
        f"<p>Hello {user.full_name}, your registration was successful.</p>"
        f"<p><b>Role:</b> {role}<br><b>Organization:</b> {organization.name}<br>"
        f"<b>Account status:</b> {account_state}</p>"
        + ("<p>Your account is ready. You can now sign in and set up your organization.</p>"
           if role == "Admin" else
           "<p>Your membership request has been sent to the organization Admin. You can sign in after approval.</p>")
        + "<p>If you did not create this account, contact MECHNAR support.</p><p>— MECHNAR</p></div>"
    )
    if not _send_mechnar_email(email, registration_subject, registration_text, registration_html):
        current_app.logger.warning("Registration succeeded, but confirmation email could not be delivered to %s.", email)

    if role == "Admin":
        return jsonify({
            "message": "Admin account created. Email verification has not yet been configured.",
            "user": user.to_dict(),
            "organization_code": organization.organization_code,
        }), 201

    return jsonify({
        "message": "Membership request submitted. An Admin must approve it before you can sign in. Email notifications are not configured, but the request is in the Admin's Invitations page.",
        "user": user.to_dict(),
        "membership_request": membership_request.to_dict(),
        "membership_status": "pending",
    }), 201


@auth_bp.route("/me", methods=["GET", "PATCH"])
def current_user():
    try:
        verify_jwt_in_request()
        user_id = get_jwt_identity()
        user = db.session.get(User, int(user_id))
        if user is None:
            return json_error("User not found.", 404)
        if user.account_status not in {"active", "termination_pending"}:
            return json_error("Your account is no longer active.", 403)

        if request.method == "PATCH":
            data = request.get_json(silent=True) or {}
            if "full_name" in data:
                full_name = data.get("full_name")
                if not isinstance(full_name, str) or not 2 <= len(full_name.strip()) <= 120:
                    return json_error("Full name must contain 2 to 120 characters.", 400)
                user.full_name = full_name.strip()
            if "skills" in data:
                skills = data.get("skills")
                if not isinstance(skills, list) or len(skills) > 40:
                    return json_error("Add up to 40 skills.", 400)
                cleaned_skills = []
                seen_skills = set()
                for skill in skills:
                    if not isinstance(skill, str):
                        return json_error("Each skill must be text.", 400)
                    label = skill.strip()
                    if not 1 <= len(label) <= 60:
                        return json_error("Each skill must contain 1 to 60 characters.", 400)
                    key = label.casefold()
                    if key not in seen_skills:
                        cleaned_skills.append(label)
                        seen_skills.add(key)
                user.skills = cleaned_skills
            if "phone" in data:
                phone = data.get("phone")
                if phone is not None and not isinstance(phone, str):
                    return json_error("Phone must be text.", 400)
                phone = (phone or "").strip()
                if len(phone) > 30:
                    return json_error("Phone must be 30 characters or fewer.", 400)
                user.phone = phone or None
            if "current_password" in data or "new_password" in data:
                current_password = data.get("current_password")
                new_password = data.get("new_password")
                if not isinstance(current_password, str) or not current_password:
                    return json_error("Current password is required.", 400)
                if not user.check_password(current_password):
                    return json_error("Current password is incorrect.", 400)
                if not isinstance(new_password, str) or len(new_password) < 8:
                    return json_error("New password must be at least 8 characters long.", 400)
                if len(new_password) > 128:
                    return json_error("New password is too long.", 400)
                user.set_password(new_password)

            if "avatar_url" in data:
                avatar_url = data.get("avatar_url")
                if avatar_url is not None and not isinstance(avatar_url, str):
                    return json_error("Avatar URL must be text.", 400)
                avatar_url = (avatar_url or "").strip()
                if len(avatar_url) > 500 or (
                    avatar_url and not avatar_url.startswith(("https://", "http://"))
                ):
                    return json_error("Avatar URL must be an HTTP(S) URL of at most 500 characters.", 400)
                user.avatar_url = avatar_url or None

            if "personnel_avatar_url" in data:
                personnel_avatar_url = data.get("personnel_avatar_url")
                if personnel_avatar_url is not None and not isinstance(personnel_avatar_url, str):
                    return json_error("Personnel profile picture must be text.", 400)
                personnel_avatar_url = (personnel_avatar_url or "").strip()
                is_remote_image = personnel_avatar_url.startswith(("https://", "http://")) and len(personnel_avatar_url) <= 500
                is_image_data = (
                    len(personnel_avatar_url) <= 200000
                    and re.match(r"^data:image/(?:jpeg|png|webp);base64,[A-Za-z0-9+/]+={0,2}$", personnel_avatar_url)
                )
                if personnel_avatar_url and not (is_remote_image or is_image_data):
                    return json_error("Use a valid image URL or a compressed PNG, JPG, or WEBP image under 150 KB.", 400)
                user.personnel_avatar_url = personnel_avatar_url or None

            if "preferences" in data:
                incoming = data.get("preferences")
                if not isinstance(incoming, dict) or len(str(incoming)) > 20000:
                    return json_error("Preferences must be a valid settings object.", 400)
                allowed = {
                    "language", "dateFormat", "timeFormat", "timeZone",
                    "currency", "theme", "notifications", "reports", "privacy",
                }
                if any(key not in allowed for key in incoming):
                    return json_error("One or more preference fields are not supported.", 400)

                cleaned = {}
                choices = {
                    "language": {"en", "es", "ar", "hi", "ur", "zh"},
                    "dateFormat": {"YYYY-MM-DD", "DD/MM/YYYY", "MM/DD/YYYY", "DD Mon YYYY"},
                    "timeFormat": {"12", "24"},
                    "theme": {"default", "light", "black"},
                    "currency": {
                        "USD", "EUR", "GBP", "INR", "CNY", "JPY", "KRW", "AED",
                        "SAR", "QAR", "KWD", "BHD", "OMR", "JOD", "SGD", "AUD", "CAD", "CHF", "NZD",
                        "HKD", "TWD", "THB", "IDR", "MYR", "PHP", "VND", "BDT", "PKR", "LKR", "NPR",
                        "ZAR", "NGN", "KES", "EGP", "TRY", "BRL", "MXN", "ARS", "CLP", "COP", "PEN",
                        "UYU", "DOP", "PLN", "CZK", "HUF", "RON", "SEK", "NOK", "DKK", "ISK", "RUB",
                        "ILS", "UAH", "MAD", "GHS", "UGX", "TZS", "ETB", "KZT", "MUR",
                    },
                }
                for key, options in choices.items():
                    if key in incoming:
                        value = incoming[key]
                        if not isinstance(value, str) or value not in options:
                            return json_error(f"Invalid {key} preference.", 400)
                        cleaned[key] = value
                if "timeZone" in incoming:
                    zone = incoming["timeZone"]
                    if not isinstance(zone, str) or not 1 <= len(zone) <= 100:
                        return json_error("Invalid time zone preference.", 400)
                    cleaned["timeZone"] = zone

                nested_rules = {
                    "notifications": {"inApp", "taskUpdates", "announcements", "security", "email"},
                    "reports": {"exportFormat", "dateRange", "includeArchived"},
                    "privacy": {"restricted", "restrictedVisibility"},
                }
                for section, keys in nested_rules.items():
                    if section not in incoming:
                        continue
                    value = incoming[section]
                    if not isinstance(value, dict) or any(key not in keys for key in value):
                        return json_error(f"Invalid {section} preferences.", 400)
                    current = user.preferences.get(section, {}) if isinstance(user.preferences, dict) else {}
                    merged = dict(current) if isinstance(current, dict) else {}
                    for key, setting in value.items():
                        if section in {"notifications", "privacy"}:
                            if not isinstance(setting, bool):
                                return json_error(f"{section} preferences must be true or false.", 400)
                        elif key == "exportFormat":
                            if not isinstance(setting, str) or setting not in {"csv", "xlsx", "json", "pdf"}:
                                return json_error("Invalid export format preference.", 400)
                        elif key == "dateRange":
                            if str(setting) not in {"7", "30", "90", "365"}:
                                return json_error("Invalid report date range preference.", 400)
                            setting = str(setting)
                        elif key == "includeArchived" and not isinstance(setting, bool):
                            return json_error("Include archived must be true or false.", 400)
                        merged[key] = setting
                    cleaned[section] = merged

                merged_preferences = dict(user.preferences) if isinstance(user.preferences, dict) else {}
                merged_preferences.update(cleaned)
                user.preferences = merged_preferences

            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                return json_error("Personal settings could not be saved.", 500)

        return jsonify({"user": user.to_dict()}), 200
    except Exception:
        db.session.rollback()
        # No valid login cookie means the browser has no active session.
        return json_error("Authentication required.", 401)


@auth_bp.route("/me/qualifications", methods=["GET", "POST"])
def current_user_qualifications():
    try:
        verify_jwt_in_request()
        user = db.session.get(User, int(get_jwt_identity()))
        if user is None or user.account_status not in {"active", "termination_pending"}:
            return json_error("Authentication required.", 401)

        from app.models.profile_qualification import ProfileQualification
        if request.method == "GET":
            rows = ProfileQualification.query.filter_by(user_id=user.id).order_by(
                ProfileQualification.created_at.desc()
            ).all()
            return jsonify({"qualifications": [{
                "id": row.id, "title": row.title, "issuer": row.issuer,
                "issue_date": row.issue_date, "file_name": row.file_name,
                "mime_type": row.mime_type,
                "created_at": row.created_at.isoformat() if row.created_at else None
            } for row in rows]}), 200

        title = (request.form.get("title") or "").strip()
        issuer = (request.form.get("issuer") or "").strip()
        issue_date = (request.form.get("issue_date") or "").strip()
        upload = request.files.get("file")
        if not 2 <= len(title) <= 180:
            return json_error("Qualification title must contain 2 to 180 characters.", 400)
        if len(issuer) > 180 or len(issue_date) > 20:
            return json_error("Issuer or issue date is too long.", 400)
        if upload is None or not upload.filename:
            return json_error("Attach the qualification document.", 400)
        from werkzeug.utils import secure_filename
        filename = secure_filename(upload.filename)[:255]
        extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        allowed = {"pdf": "application/pdf", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp"}
        if extension not in allowed:
            return json_error("Use a PDF, PNG, JPG or WEBP qualification document.", 400)
        data = upload.stream.read(5 * 1024 * 1024 + 1)
        if not data or len(data) > 5 * 1024 * 1024:
            return json_error("Qualification documents must be smaller than 5 MB.", 400)
        valid_signature = (
            (extension == "pdf" and data.startswith(b"%PDF-")) or
            (extension == "png" and data.startswith(b"\x89PNG\r\n\x1a\n")) or
            (extension in {"jpg", "jpeg"} and data.startswith(b"\xff\xd8\xff")) or
            (extension == "webp" and len(data) > 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP")
        )
        if not valid_signature:
            return json_error("The uploaded file does not match its file type.", 400)
        row = ProfileQualification(
            user_id=user.id, title=title, issuer=issuer or None,
            issue_date=issue_date or None, file_name=filename,
            mime_type=allowed[extension], file_data=data
        )
        db.session.add(row)
        db.session.commit()
        return jsonify({"qualification": {
            "id": row.id, "title": row.title, "issuer": row.issuer,
            "issue_date": row.issue_date, "file_name": row.file_name,
            "mime_type": row.mime_type
        }}), 201
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Personnel qualification request failed.")
        return json_error("Qualification details could not be processed.", 500)


@auth_bp.delete("/me/qualifications/<int:qualification_id>")
def delete_current_user_qualification(qualification_id):
    try:
        verify_jwt_in_request()
        user = db.session.get(User, int(get_jwt_identity()))
        if user is None or user.account_status not in {"active", "termination_pending"}:
            return json_error("Authentication required.", 401)
        from app.models.profile_qualification import ProfileQualification
        row = ProfileQualification.query.filter_by(id=qualification_id, user_id=user.id).first()
        if row is None:
            return json_error("Qualification record not found.", 404)
        db.session.delete(row)
        db.session.commit()
        return jsonify({"message": "Qualification removed."}), 200
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Personnel qualification removal failed.")
        return json_error("Qualification could not be removed.", 500)


@auth_bp.post("/logout")
def logout():
    """Clear the authenticated browser session cookies."""
    response = jsonify({"message": "Logged out successfully."})
    unset_jwt_cookies(response)
    return response, 200


@auth_bp.post("/login")
def login():
    data = request.get_json(silent=True) or {}

    email = data.get("email")
    password = data.get("password")

    if not isinstance(email, str) or not isinstance(password, str):
        return json_error("Email and password are required.", 400)

    email = email.strip().lower()

    if not email or not password:
        return json_error("Email and password are required.", 400)

    try:
        user = User.query.filter(
            func.lower(User.email) == email
        ).first()

        if user is None or not user.check_password(password):
            return json_error("Invalid email or password.", 401)

        if user.account_status not in {"active", "termination_pending"}:
            return json_error(
                "Your account is pending approval or unavailable.",
                403,
            )

        if user.organization is not None and user.organization.status == "archived" and user.role != "Admin":
            return json_error(
                "This organization is archived. Contact its Admin before signing in again.",
                403,
            )

        first_login = user.last_login_at is None
        user.last_login_at = datetime.now(timezone.utc)
        db.session.commit()

        access_token = create_access_token(
            identity=str(user.id),
            additional_claims={"user_id": user.id},
        )
        refresh_token = create_refresh_token(identity=str(user.id))

        response = jsonify({
            "message": "Login successful.",
            "first_login": first_login,
            "user": user.to_dict(),
            "token": access_token,
            "refresh_token": refresh_token,
        })
        response.headers["Cache-Control"] = "no-store"
        set_access_cookies(response, access_token)
        set_refresh_cookies(response, refresh_token)
        return response, 200

    except Exception:
        db.session.rollback()
        current_app.logger.exception("Login failed unexpectedly.")
        return json_error("Login failed due to a server error.", 500)

def _send_mechnar_email(recipient, subject, text_body, html_body=None, reset_code=None):
    """Send a MECHNAR transactional email using the first working configured provider.

    Provider failures are isolated: a stale/partial Apps Script configuration must
    not prevent a configured Resend provider from sending the message.
    """
    import json
    import os
    import smtplib
    import ssl
    import urllib.request
    from email.message import EmailMessage

    def configured_value(*names, default=""):
        for name in names:
            value = os.getenv(name)
            if value is None or not str(value).strip():
                value = current_app.config.get(name)
            if value is not None and str(value).strip():
                return str(value).strip()
        return default

    attempted_provider = False

    # Google Apps Script is the selected MECHNAR transactional mail provider.
    # Do not silently fall back after a relay error: the request may have reached
    # Gmail even if the HTTP response was lost, and a fallback could send duplicates.
    mail_webapp_url = configured_value("MECHNAR_MAIL_WEBAPP_URL")
    mail_secret = configured_value("MECHNAR_SECRET")
    if mail_webapp_url or mail_secret:
        if not mail_webapp_url or not mail_secret:
            current_app.logger.error(
                "Google Apps Script relay requires both MECHNAR_MAIL_WEBAPP_URL and MECHNAR_SECRET."
            )
            return False
        try:
            payload = json.dumps({
                "email": recipient,
                "to": recipient,
                "from": configured_value(
                    "MECHNAR_MAIL_FROM_EMAIL", default="mail.mechnar.business@gmail.com"
                ),
                "subject": subject,
                "text": text_body,
                "html": html_body or "",
                "secret": mail_secret,
                **({"code": str(reset_code)} if reset_code is not None else {}),
            }).encode("utf-8")
            req = urllib.request.Request(
                mail_webapp_url, data=payload,
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with urllib.request.urlopen(req, timeout=25) as response:
                result = json.loads(response.read().decode("utf-8"))
            if result.get("success") is True:
                current_app.logger.info("MECHNAR email accepted by Google Apps Script.")
                return True
            current_app.logger.error("Google Apps Script returned an unsuccessful email response.")
        except Exception:
            current_app.logger.exception("Google Apps Script email delivery failed.")
        return False

    # Resend uses HTTPS and is compatible with Render's free web-service network policy.
    api_key = configured_value("RESEND_API_KEY")
    resend_sender = configured_value("RESEND_FROM_EMAIL")
    if api_key and resend_sender:
        attempted_provider = True
        try:
            import resend
            resend.api_key = api_key
            result = resend.Emails.send({
                "from": resend_sender,
                "to": [recipient],
                "subject": subject,
                "html": html_body or "",
                "text": text_body,
            })
            if result:
                current_app.logger.info("MECHNAR transactional email accepted by Resend.")
                return True
            current_app.logger.error("Resend returned no message result for a MECHNAR email.")
        except Exception:
            current_app.logger.exception("Resend email delivery failed; trying the next configured provider.")
    elif api_key or resend_sender:
        current_app.logger.warning(
            "Resend email is only partially configured; both RESEND_API_KEY and RESEND_FROM_EMAIL are required."
        )

    # SMTP remains a supported fallback, although some hosting plans block outbound SMTP.
    host = configured_value("SMTP_HOST", "MAIL_SERVER", default="smtp.gmail.com")
    try:
        port = int(configured_value("SMTP_PORT", "MAIL_PORT", default="587"))
    except (TypeError, ValueError):
        current_app.logger.error("Transactional email SMTP port must be numeric.")
        port = None
    username = configured_value("SMTP_EMAIL", "GMAIL_SENDER", "MAIL_USERNAME")
    password = configured_value("SMTP_PASSWORD", "GMAIL_APP_PASSWORD", "MAIL_PASSWORD").replace(" ", "")
    sender = configured_value("MAIL_DEFAULT_SENDER", default=f"MECHNAR <{username}>")
    use_tls = configured_value("SMTP_USE_TLS", "MAIL_USE_TLS", default="true").lower() in {
        "1", "true", "yes", "on"
    }

    if username and password and port is not None:
        attempted_provider = True
        message = EmailMessage()
        message["From"] = sender
        message["To"] = recipient
        message["Subject"] = subject
        message.set_content(text_body)
        if html_body:
            message.add_alternative(html_body, subtype="html")
        try:
            with smtplib.SMTP(host, port, timeout=8) as smtp:
                smtp.ehlo()
                if use_tls:
                    smtp.starttls(context=ssl.create_default_context())
                    smtp.ehlo()
                smtp.login(username, password)
                smtp.send_message(message, from_addr=username, to_addrs=[recipient])
            return True
        except Exception:
            current_app.logger.exception("SMTP email delivery failed.")
    elif username or password:
        current_app.logger.warning(
            "SMTP email is only partially configured; both sender email and password are required."
        )

    if not attempted_provider:
        current_app.logger.error(
            "No transactional email provider is configured. Configure the Google Apps Script relay, Resend, or SMTP."
        )
    return False

def _send_password_reset_email(recipient, code):
    subject = "Your MECHNAR password recovery code"
    text_body = (
        f"Your MECHNAR password recovery code is: {code}\\n\\n"
        "This one-time code expires in 10 minutes. If you did not request this, "
        "you can ignore this email."
    )
    html_body = (
        "<div style='font-family:Arial,sans-serif;max-width:520px;margin:auto;color:#172033'>"
        "<h2>Reset your MECHNAR password</h2><p>Use this one-time code:</p>"
        f"<p style='font-size:30px;font-weight:700;letter-spacing:8px'>{code}</p>"
        "<p>This code expires in 10 minutes. If you did not request this, ignore this email.</p>"
        "<p>— MECHNAR Security</p></div>"
    )
    return _send_mechnar_email(recipient, subject, text_body, html_body, reset_code=code)


@auth_bp.post("/forgot-password")
@limiter.limit("5 per hour")
def forgot_password():
    data = request.get_json(silent=True) or {}
    email = str(data.get("email") or "").strip().lower()
    if not email or len(email) > 254 or "@" not in email:
        return json_error("Enter the email address registered to your account.", 400)

    # Return the same response whether or not the address exists to prevent account discovery.
    generic = {"message": "If an account exists for that email, a reset code will be sent shortly."}
    # Password recovery is independent of application role and membership state.
    # Pending Staff/Supervisor accounts must be able to recover credentials before
    # approval; terminated accounts remain non-loginable even after a reset.
    user = User.query.filter(func.lower(User.email) == email).first()
    if user is None or user.account_status == "terminated":
        return jsonify(generic), 200

    now = datetime.now(timezone.utc)
    PasswordResetCode.query.filter_by(user_id=user.id, used_at=None).delete(synchronize_session=False)
    code = f"{secrets.randbelow(1_000_000):06d}"
    record = PasswordResetCode(
        user_id=user.id,
        code_hash=hashlib.sha256(code.encode("utf-8")).hexdigest(),
        expires_at=now + timedelta(minutes=10),
    )
    db.session.add(record)
    try:
        db.session.commit()
        if not _send_password_reset_email(user.email, code):
            db.session.delete(record)
            db.session.commit()
            return json_error("Password recovery email is not configured. Please contact MECHNAR support.", 503)
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Could not issue password reset code.")
        return json_error("Could not send a password reset email right now. Please try again later.", 503)

    return jsonify(generic), 200


@auth_bp.post("/reset-password")
@limiter.limit("10 per hour")
def reset_password():
    data = request.get_json(silent=True) or {}
    email = str(data.get("email") or "").strip().lower()
    code = str(data.get("code") or "").strip()
    password = data.get("new_password")
    if not email or not isinstance(password, str) or len(password) < 8 or len(password) > 128:
        return json_error("Enter your registered email and a new password of 8 to 128 characters.", 400)
    if len(code) != 6 or not code.isdigit():
        return json_error("Enter the six-digit code sent to your email.", 400)

    user = User.query.filter(func.lower(User.email) == email).first()
    if user is None:
        return json_error("The code is invalid or expired. Request a new code and try again.", 400)

    now = datetime.now(timezone.utc)
    records = PasswordResetCode.query.filter_by(user_id=user.id, used_at=None).order_by(PasswordResetCode.created_at.desc()).all()
    record = next((item for item in records if (
        (item.expires_at.replace(tzinfo=timezone.utc) if item.expires_at.tzinfo is None else item.expires_at) > now
        and secrets.compare_digest(item.code_hash, hashlib.sha256(code.encode("utf-8")).hexdigest())
    )), None)
    if record is None:
        return json_error("The code is invalid or expired. Request a new code and try again.", 400)

    user.set_password(password)
    record.used_at = now
    # Invalidate any other outstanding codes for this account.
    for item in records:
        if item.id != record.id:
            item.used_at = now
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Could not reset password.")
        return json_error("Your password could not be changed. Please try again.", 500)

    # The password change is already committed. A mail delivery issue must not
    # misreport the successful reset or roll back the credential update.
    changed_subject = "Your MECHNAR password has been changed"
    changed_text = (
        f"Hello {user.full_name},\\n\\n"
        "Your MECHNAR account password was successfully changed.\\n\\n"
        "If you made this change, no further action is needed. If you did not "
        "change your password, contact MECHNAR support immediately and secure "
        "your email account.\\n\\n— MECHNAR Security"
    )
    changed_html = (
        "<div style='font-family:Arial,sans-serif;max-width:560px;margin:auto;color:#172033'>"
        "<h2>MECHNAR password changed</h2>"
        f"<p>Hello {user.full_name},</p>"
        "<p>Your MECHNAR account password was successfully changed.</p>"
        "<p>If you made this change, no further action is needed. If you did not, "
        "contact MECHNAR support immediately and secure your email account.</p>"
        "<p>— MECHNAR Security</p></div>"
    )
    if not _send_mechnar_email(user.email, changed_subject, changed_text, changed_html):
        current_app.logger.warning("Password reset succeeded, but security notification could not be delivered to %s.", user.email)

    response = jsonify({"message": "Password updated. You can now sign in with your new password."})
    response.headers["Cache-Control"] = "no-store"
    return response, 200



@auth_bp.get("/me/qualifications")
def list_my_qualifications():
    try:
        verify_jwt_in_request()
        user_id = int(get_jwt_identity())
        from app.models.profile_qualification import ProfileQualification
        records = ProfileQualification.query.filter_by(user_id=user_id).order_by(ProfileQualification.created_at.desc()).all()
        return jsonify({"qualifications": [{
            "id": item.id, "title": item.title, "issuer": item.issuer,
            "issue_date": item.issue_date, "file_name": item.file_name,
            "mime_type": item.mime_type, "created_at": item.created_at.isoformat()
        } for item in records]}), 200
    except Exception:
        return json_error("Authentication required.", 401)


@auth_bp.post("/me/qualifications")
def add_my_qualification():
    try:
        verify_jwt_in_request()
        user_id = int(get_jwt_identity())
        data = request.get_json(silent=True) or {}
        title = str(data.get("title") or "").strip()
        issuer = str(data.get("issuer") or "").strip()
        issue_date = str(data.get("issue_date") or "").strip()
        file_name = str(data.get("file_name") or "qualification").strip()
        mime_type = str(data.get("mime_type") or "").strip().lower()
        encoded = str(data.get("file_data") or "")
        if not 2 <= len(title) <= 180:
            return json_error("Qualification name must contain 2 to 180 characters.", 400)
        if len(issuer) > 180 or len(issue_date) > 20 or len(file_name) > 255:
            return json_error("Qualification details are too long.", 400)
        allowed = {"application/pdf", "image/jpeg", "image/png"}
        if mime_type not in allowed:
            return json_error("Upload a PDF, JPG, or PNG document.", 400)
        import base64
        try:
            raw = base64.b64decode(encoded, validate=True)
        except Exception:
            return json_error("The qualification file could not be read.", 400)
        if not raw or len(raw) > 5 * 1024 * 1024:
            return json_error("Qualification files must be smaller than 5 MB.", 400)
        from app.models.profile_qualification import ProfileQualification
        record = ProfileQualification(
            user_id=user_id, title=title, issuer=issuer or None,
            issue_date=issue_date or None, file_name=file_name,
            mime_type=mime_type, file_data=raw
        )
        db.session.add(record)
        db.session.commit()
        return jsonify({"qualification": {
            "id": record.id, "title": record.title, "issuer": record.issuer,
            "issue_date": record.issue_date, "file_name": record.file_name,
            "mime_type": record.mime_type
        }}), 201
    except Exception:
        db.session.rollback()
        return json_error("Unable to save this qualification.", 500)


@auth_bp.get("/me/qualifications/<int:qualification_id>/file")
def download_my_qualification(qualification_id):
    try:
        verify_jwt_in_request()
        user_id = int(get_jwt_identity())
        from app.models.profile_qualification import ProfileQualification
        from flask import Response
        item = ProfileQualification.query.filter_by(id=qualification_id, user_id=user_id).first()
        if item is None:
            return json_error("Qualification not found.", 404)
        response = Response(item.file_data, mimetype=item.mime_type)
        safe_name = item.file_name.replace('"', "")
        response.headers["Content-Disposition"] = 'attachment; filename="' + safe_name + '"'
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except Exception:
        return json_error("Authentication required.", 401)


@auth_bp.delete("/me/qualifications/<int:qualification_id>")
def delete_my_qualification(qualification_id):
    try:
        verify_jwt_in_request()
        user_id = int(get_jwt_identity())
        from app.models.profile_qualification import ProfileQualification
        item = ProfileQualification.query.filter_by(id=qualification_id, user_id=user_id).first()
        if item is None:
            return json_error("Qualification not found.", 404)
        db.session.delete(item)
        db.session.commit()
        return jsonify({"success": True}), 200
    except Exception:
        db.session.rollback()
        return json_error("Unable to remove this qualification.", 500)
