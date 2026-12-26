"""
Authentication routes blueprint.

Handles user registration, login, logout, password management, and profile updates.
"""

from typing import Tuple, Optional, Union
from datetime import datetime
import re
import secrets
from urllib.parse import SplitResult, parse_qs, urlencode, urlsplit
import pytz
import requests as http_requests
from flask import (
    Blueprint,
    current_app,
    render_template,
    request,
    flash,
    redirect,
    url_for,
    g,
    session,
)
from sqlalchemy.exc import IntegrityError
from werkzeug.wrappers import Response
from flask_limiter.errors import RateLimitExceeded

from extensions import db, bcrypt, mail, limiter
from models import User
from forms import (
    UserAddForm,
    LoginForm,
    UpdatePasswordForm,
    UpdateEmailForm,
    UpdateUsernameForm,
    RequestPasswordResetForm,
    ResetPasswordForm,
)
from utils import (
    require_login,
    do_login,
    do_logout,
    send_generic_invitation_email,
    send_welcome_email,
    get_est_now,
    CURR_USER_KEY,
)
from constants import FlashCategory, DEFAULT_TIMEZONE
from logging_config import logger

auth_bp = Blueprint("auth", __name__)

# Amazon's account-linking redirect paths (see _alexa_redirect_vendor_id)
_ALEXA_LINK_PATH = re.compile(r"/api/skill/link/([A-Za-z0-9]+)")
_ALEXA_APP_LINK_PATH = "/spa/skill/account-linking-status.html"
_ALEXA_VENDOR_ID = re.compile(r"[A-Za-z0-9]+")


def _verify_hcaptcha(token: str) -> bool:
    secret = current_app.config.get("HCAPTCHA_SECRET_KEY")
    if not secret:
        return True
    try:
        resp = http_requests.post(
            "https://hcaptcha.com/siteverify",
            data={"secret": secret, "response": token},
            timeout=5,
        )
        return resp.json().get("success", False)
    except Exception:
        return False


@auth_bp.route("/register", methods=["GET", "POST"])
@limiter.limit("5 per hour", methods=["POST"])
def register() -> Union[str, Response]:
    form = UserAddForm()
    site_key = current_app.config.get("HCAPTCHA_SITE_KEY")

    def _render_register():
        return render_template("register.html", form=form, hcaptcha_site_key=site_key)

    if form.validate_on_submit():
        if not _verify_hcaptcha(request.form.get("h-captcha-response", "")):
            flash("Please complete the CAPTCHA.", "danger")
            return _render_register()

        user = User.signup(
            username=form.username.data.strip().capitalize(),
            password=form.password.data,
            email=form.email.data.strip(),
        )

        try:
            db.session.add(user)
            db.session.commit()
        except IntegrityError as error:
            db.session.rollback()
            if "users_email_key" in str(error.orig):
                flash("Email already taken", "danger")
            elif "users_username_key" in str(error.orig):
                flash("Username already taken", "danger")
            else:
                flash("An error occurred. Please try again.", "danger")
            return _render_register()

        do_login(user)

        # A mail outage shouldn't block signup; the account already exists
        try:
            send_welcome_email(user)
        except Exception as e:
            logger.error(f"Failed to send welcome email: {e}", exc_info=True)

        flash("Welcome! Please create or join a household to get started.", "info")
        return redirect(url_for("main.household_setup"))

    return _render_register()


@auth_bp.errorhandler(RateLimitExceeded)
def handle_rate_limit(error: RateLimitExceeded) -> Response:
    """Show a friendly reset time when a rate limit triggers."""
    reset_at = getattr(error, "reset_at", None) or datetime.utcnow()
    if reset_at.tzinfo is None:
        reset_at = pytz.utc.localize(reset_at)
    local_zone = pytz.timezone(DEFAULT_TIMEZONE)
    reset_local = reset_at.astimezone(local_zone)
    reset_str = reset_local.strftime("%I:%M %p")
    flash(
        f"You've hit the rate limit. Please try again after {reset_str} {local_zone.zone}.",
        FlashCategory.WARNING,
    )
    return redirect(request.referrer or url_for("auth.register"))


@auth_bp.route("/login", methods=["GET", "POST"])
@limiter.limit("10 per minute", methods=["POST"])
def login() -> Union[str, Response]:
    """
    Handle user login.

    Rate limited to 10 attempts per minute to prevent brute force attacks.

    Returns:
        Rendered login template or redirect to homepage
    """
    form = LoginForm()

    if form.validate_on_submit():
        user = User.authenticate(
            form.username.data.strip().capitalize(), form.password.data
        )

        if user:
            do_login(user)
            flash(f"Hello, {user.username}!", "success")
            return redirect(url_for("main.homepage"))

        flash("Invalid credentials.", "danger")

    return render_template("login.html", form=form)


@auth_bp.route("/logout")
def logout() -> Response:
    """
    Handle user logout.

    Returns:
        Redirect to login page
    """
    do_logout()
    flash("Successfully logged out", "success")
    return redirect(url_for("auth.login"))


@auth_bp.route("/profile", methods=["GET", "POST"])
@require_login
def profile() -> Union[str, Response]:
    """
    Display user profile page and handle Alexa settings updates.

    Returns:
        Rendered profile template or redirect
    """
    from forms import AlexaSettingsForm
    from models import GroceryList, HouseholdMember

    alexa_form = AlexaSettingsForm()

    # Build list of pantry lists the user can use for Alexa
    accessible_lists = []

    # Household-scoped lists for households the user belongs to
    memberships = HouseholdMember.query.filter_by(user_id=g.user.id).all()
    household_ids = [m.household_id for m in memberships if m.household_id]

    if household_ids:
        household_lists = (
            GroceryList.query.filter(GroceryList.household_id.in_(household_ids))
            .order_by(GroceryList.name.asc())
            .all()
        )
        accessible_lists.extend(household_lists)

    # Build choices for the SelectField
    choices = [(0, "-- None (Alexa will create a new list) --")]
    for gl in accessible_lists:
        label = gl.name
        if gl.household_id:
            from models import Household

            household = Household.query.get(gl.household_id)
            if household:
                label = f"{gl.name} ({household.name})"
        choices.append((gl.id, label))

    alexa_form.default_grocery_list_id.choices = choices

    if alexa_form.validate_on_submit():
        # Update access token (allow clearing)
        token_val = (alexa_form.alexa_access_token.data or "").strip()
        g.user.alexa_access_token = token_val or None

        # Update default pantry list selection
        selected_id = alexa_form.default_grocery_list_id.data

        if selected_id == 0:
            g.user.alexa_default_grocery_list_id = None
        else:
            # Ensure the selected list is one of the accessible lists
            valid_ids = {gl.id for gl in accessible_lists}
            if selected_id not in valid_ids:
                flash("Invalid pantry list selection for Alexa.", "danger")
                return redirect(url_for("auth.profile"))
            g.user.alexa_default_grocery_list_id = selected_id

        try:
            db.session.commit()
            flash("Alexa settings updated!", "success")
        except Exception as e:
            db.session.rollback()
            flash("Error saving Alexa settings", "danger")

        return redirect(url_for("auth.profile"))

    # Pre-populate form fields on GET
    if request.method == "GET":
        alexa_form.alexa_access_token.data = g.user.alexa_access_token or ""
        if g.user.alexa_default_grocery_list_id:
            alexa_form.default_grocery_list_id.data = (
                g.user.alexa_default_grocery_list_id
            )
        else:
            alexa_form.default_grocery_list_id.data = 0

    return render_template("profile.html", alexa_form=alexa_form)


@auth_bp.route("/delete-account", methods=["POST"])
@require_login
def delete_account() -> Response:
    """
    Delete user account.

    Returns:
        Redirect to login page
    """
    user = g.user
    do_logout()
    db.session.delete(user)
    db.session.commit()
    flash("Account deleted successfully", "success")
    return redirect(url_for("auth.login"))


@auth_bp.route("/update-password", methods=["GET", "POST"])
@require_login
def update_password() -> Union[str, Response]:
    """
    Handle password update.

    Returns:
        Rendered password update template or redirect to profile
    """
    form = UpdatePasswordForm()

    if form.validate_on_submit():
        try:
            g.user.change_password(
                form.current_password.data, form.new_password.data, form.confirm.data
            )
            db.session.commit()
            flash("Password updated successfully!", "success")
            return redirect(url_for("auth.profile"))
        except ValueError as e:
            flash(str(e), "danger")

    return render_template("update_password.html", form=form)


@auth_bp.route("/update-email", methods=["GET", "POST"])
@require_login
def update_email() -> Union[str, Response]:
    """
    Handle email update.

    Returns:
        Rendered email update template or redirect to profile
    """
    form = UpdateEmailForm()

    if form.validate_on_submit():
        if not bcrypt.check_password_hash(g.user.password, form.password.data):
            flash("Incorrect password", "danger")
            return render_template("update_email.html", form=form)

        try:
            g.user.email = form.email.data.strip()
            db.session.commit()
            flash("Email updated successfully!", "success")
            return redirect(url_for("auth.profile"))
        except IntegrityError:
            db.session.rollback()
            flash("Email already in use", "danger")

    return render_template("update_email.html", form=form)


@auth_bp.route("/update-username", methods=["GET", "POST"])
@require_login
def update_username() -> Union[str, Response]:
    """
    Handle username update.

    Returns:
        Rendered username update template or redirect to profile
    """
    form = UpdateUsernameForm()

    if form.validate_on_submit():
        if not bcrypt.check_password_hash(g.user.password, form.password.data):
            flash("Incorrect password", "danger")
            return render_template("update_username.html", form=form)

        try:
            g.user.username = form.username.data.strip().capitalize()
            db.session.commit()
            flash("Username updated successfully!", "success")
            return redirect(url_for("auth.profile"))
        except IntegrityError:
            db.session.rollback()
            flash("Username already taken", "danger")

    return render_template("update_username.html", form=form)


@auth_bp.route("/forgot-password", methods=["GET", "POST"])
@limiter.limit("3 per hour", methods=["POST"])
def forgot_password() -> Union[str, Response]:
    """
    Handle password reset request.

    Rate limited to 3 requests per hour to prevent abuse.

    Returns:
        Rendered forgot password template or redirect to login
    """
    form = RequestPasswordResetForm()

    if form.validate_on_submit():
        user = User.query.filter_by(email=form.email.data.strip()).first()

        if user:
            # Generate reset token
            if user.reset_token and user.reset_token_expiry and get_est_now() < user.reset_token_expiry:
                expires_at = user.reset_token_expiry.astimezone(pytz.timezone(DEFAULT_TIMEZONE))
                flash(
                    f"A reset link was already sent—please check your email. Link expires at {expires_at.strftime('%I:%M %p')} {DEFAULT_TIMEZONE}.",
                    FlashCategory.INFO,
                )
                return redirect(url_for("auth.login"))

            user.generate_password_reset_token()
            db.session.commit()

            # Send reset email (implementation in models.py)
            try:
                user.send_password_reset_email(mail)
                flash("Password reset instructions sent to your email", "info")
            except Exception as e:
                logger.error(f"Error sending password reset email: {e}", exc_info=True)
                flash("Error sending email. Please try again later.", "danger")
        else:
            # Don't reveal if email exists (security best practice)
            flash(
                "If that email exists, password reset instructions have been sent",
                "info",
            )

        return redirect(url_for("auth.login"))

    return render_template("forgot_password.html", form=form)


@auth_bp.route("/reset-password/<token>", methods=["GET", "POST"])
@limiter.limit("5 per hour", methods=["POST"])
def reset_password(token: str) -> Union[str, Response]:
    """
    Handle password reset with token.

    Args:
        token: Password reset token

    Returns:
        Rendered reset password template or redirect to login
    """
    user = User.verify_password_reset_token(token)

    if not user:
        flash("Invalid or expired reset link", "danger")
        return redirect(url_for("auth.login"))

    form = ResetPasswordForm()

    if form.validate_on_submit():
        user.password = bcrypt.generate_password_hash(form.password.data).decode(
            "utf-8"
        )
        user.password_reset_token = None
        user.password_reset_expires = None
        db.session.commit()

        flash("Password reset successfully! Please log in.", "success")
        return redirect(url_for("auth.login"))

    return render_template("reset_password.html", form=form, token=token)


@auth_bp.route("/send-invite", methods=["POST"])
@require_login
@limiter.limit("5 per hour", methods=["POST"])
def send_invite_email() -> Response:
    """
    Send a generic invitation email to someone.

    Returns:
        Redirect to registration page with success/error message
    """
    invite_email = request.form.get("invite_email", "").strip()
    invite_name = request.form.get("invite_name", "").strip()[:50]
    sender_name = request.form.get("sender_name", "").strip()[:50]

    if not invite_email:
        flash("Please provide an email address", "danger")
        return redirect(url_for("auth.register"))

    try:
        send_generic_invitation_email(invite_email, invite_name, sender_name)
        flash(f"✅ Invitation sent to {invite_email}!", "success")
    except Exception as e:
        logger.error(f"Failed to send invitation email: {e}", exc_info=True)
        flash("❌ Failed to send invitation email. Please try again.", "danger")

    return redirect(url_for("auth.register"))


def _alexa_redirect_vendor_id(parts: SplitResult) -> Optional[str]:
    """The vendor ID in one of Amazon's two account-linking redirect shapes.

    * Console-listed: /api/skill/link/<vendor id> (no query)
    * Alexa app: /spa/skill/account-linking-status.html?vendorId=<vendor id>
    """
    match = _ALEXA_LINK_PATH.fullmatch(parts.path)
    if match and not parts.query:
        return match.group(1)

    if parts.path == _ALEXA_APP_LINK_PATH:
        params = parse_qs(parts.query, keep_blank_values=True)
        vendor_ids = params.get("vendorId", [])
        if list(params) == ["vendorId"] and len(vendor_ids) == 1:
            if _ALEXA_VENDOR_ID.fullmatch(vendor_ids[0]):
                return vendor_ids[0]
    return None


def _is_allowed_alexa_redirect(redirect_uri: str) -> bool:
    """True only for Amazon's account-linking redirect URLs for our skill.

    Anything else could hand the user's token to an attacker's site, or,
    with another developer's vendor ID, to their skill via Amazon.
    """
    try:
        parts = urlsplit(redirect_uri)
        port = parts.port
    except ValueError:
        return False

    if not (
        parts.scheme == "https"
        and parts.hostname in current_app.config["ALEXA_REDIRECT_HOSTS"]
        and port is None
        and not parts.username
        and not parts.password
        and not parts.fragment
    ):
        return False

    vendor_id = _alexa_redirect_vendor_id(parts)
    return vendor_id is not None and vendor_id == current_app.config["ALEXA_VENDOR_ID"]


def _alexa_token_redirect(user: User, redirect_uri: str, state: str) -> Response:
    """Send the user back to Alexa with their access token (implicit grant)."""
    if not user.alexa_access_token:
        user.alexa_access_token = secrets.token_urlsafe(32)
        db.session.commit()

    session.pop("alexa_oauth", None)
    fragment = urlencode(
        {
            "access_token": user.alexa_access_token,
            "token_type": "Bearer",
            "state": state,
        }
    )
    return redirect(f"{redirect_uri}#{fragment}")


@auth_bp.route("/alexa/authorize", methods=["GET", "POST"])
@auth_bp.route("/api/alexa/authorize", methods=["GET", "POST"])
@auth_bp.route("/api/alex/authorize", methods=["GET", "POST"])
def alexa_authorize() -> Union[str, Response, Tuple[str, int]]:
    """
    OAuth 2.0 Implicit Grant endpoint for Alexa Account Linking.

    Handles the authorization flow for linking Alexa accounts to Auto-Cart users.
    Supports legacy Alexa console paths so account linking keeps working even if
    the saved Authorization URI still points at an older endpoint.
    On GET: Shows login form or generates token if already logged in
    On POST: Authenticates user and generates token

    Only Amazon's redirect URLs and our own client ID are accepted, so a
    crafted link can't send a user's token anywhere else.

    Returns:
        Redirect to Alexa with access token in URL fragment
    """
    if request.method == "GET":
        redirect_uri = request.args.get("redirect_uri", "")
        state = request.args.get("state", "")
        client_id = request.args.get("client_id", "")

        if client_id != current_app.config["ALEXA_CLIENT_ID"] or not (
            _is_allowed_alexa_redirect(redirect_uri)
        ):
            logger.warning(
                "Refused Alexa authorize request: client_id=%r redirect_uri=%r",
                client_id,
                redirect_uri,
            )
            return "Invalid Alexa account linking request.", 400

        # Store OAuth params in session for POST
        session["alexa_oauth"] = {"redirect_uri": redirect_uri, "state": state}

        # If user is already logged in, skip login form
        if CURR_USER_KEY in session:
            user = db.session.get(User, session[CURR_USER_KEY])
            if user:
                return _alexa_token_redirect(user, redirect_uri, state)

        return render_template("login.html", form=LoginForm())

    # POST: the login form. Only trust the parameters checked on GET.
    oauth_params = session.get("alexa_oauth") or {}
    redirect_uri = oauth_params.get("redirect_uri", "")
    state = oauth_params.get("state", "")

    if not _is_allowed_alexa_redirect(redirect_uri):
        flash("Authorization session expired. Please try again.", "danger")
        return redirect(url_for("auth.login"))

    form = LoginForm()

    if not form.validate_on_submit():
        flash("Invalid credentials.", "danger")
        return render_template("login.html", form=form)

    # Authenticate user
    user = User.authenticate(
        form.username.data.strip().capitalize(), form.password.data
    )

    if not user:
        flash("Invalid credentials.", "danger")
        return render_template("login.html", form=form)

    do_login(user)
    return _alexa_token_redirect(user, redirect_uri, state)
