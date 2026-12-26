"""Utility functions for the Flask application."""

import base64
from functools import wraps
from urllib.parse import urlencode
from flask import session, flash, redirect, url_for, g, Response
from typing import Optional, Dict, Any, List, Tuple, Callable, Union
from fractions import Fraction
from datetime import datetime, date
import pytz
from constants import SessionKeys, ErrorMessages, FlashCategory, DEFAULT_TIMEZONE

# Session keys - kept for backward compatibility, use SessionKeys enum in new code
CURR_USER_KEY = SessionKeys.CURR_USER
CURR_GROCERY_LIST_KEY = SessionKeys.CURR_GROCERY_LIST


# Timezone utilities
def get_est_now() -> datetime:
    """Get current time in EST timezone as a timezone-naive datetime"""
    est = pytz.timezone(DEFAULT_TIMEZONE)
    # Get current time in EST and remove timezone info for database storage
    return datetime.now(est).replace(tzinfo=None)


def get_est_date() -> date:
    """Get current date in EST timezone"""
    return get_est_now().date()


def require_login(func: Callable) -> Callable:
    """Check user is logged in"""

    @wraps(func)
    def wrapper(*args, **kwargs) -> Union[str, Response]:
        if CURR_USER_KEY not in session:
            flash(ErrorMessages.LOGIN_REQUIRED, FlashCategory.DANGER)
            return redirect(url_for("auth.login"))
        return func(*args, **kwargs)

    return wrapper


def require_admin(func: Callable) -> Callable:
    """Check user is logged in and is an admin"""

    @wraps(func)
    def wrapper(*args, **kwargs) -> Union[str, Response]:
        if CURR_USER_KEY not in session:
            flash(ErrorMessages.LOGIN_REQUIRED, FlashCategory.DANGER)
            return redirect(url_for("auth.login"))
        if not g.user or not g.user.is_admin:
            flash(ErrorMessages.ADMIN_REQUIRED, FlashCategory.DANGER)
            return redirect(url_for("main.homepage"))
        return func(*args, **kwargs)

    return wrapper


def do_login(user: Any) -> None:
    """Log in user."""
    session[CURR_USER_KEY] = user.id
    session.permanent = True  # Make session persistent


def do_logout() -> None:
    """Logout user."""
    if CURR_USER_KEY in session:
        del session[CURR_USER_KEY]
        if CURR_GROCERY_LIST_KEY in session:
            del session[CURR_GROCERY_LIST_KEY]


def initialize_session_defaults() -> None:
    """Initialize default session values if they don't exist."""
    defaults = {
        SessionKeys.SHOW_MODAL: False,
        SessionKeys.PRODUCTS_FOR_CART: [],
        SessionKeys.ITEMS_TO_CHOOSE_FROM: [],
    }

    for key, default_value in defaults.items():
        if key not in session:
            session[key] = default_value


def encode_client_credentials(client_id: str, client_secret: str) -> str:
    """Encode client credentials for API authentication."""
    client_credentials = f"{client_id}:{client_secret}"
    return base64.b64encode(client_credentials.encode()).decode()


def build_oauth_url(
    base_url: str, client_id: str, redirect_uri: str, scope: str
) -> str:
    """Build OAuth authorization URL."""
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": scope,
    }
    return f"{base_url}/authorize?{urlencode(params)}"


def safe_get_json_value(
    response_json: Dict[str, Any], key: str, default: Any = None
) -> Any:
    """Safely extract value from JSON response."""
    return response_json.get(key, default)


def validate_required_fields(**kwargs) -> List[str]:
    """Validate that required fields are present and not empty."""
    missing_fields = []
    for field_name, value in kwargs.items():
        if not value or (isinstance(value, str) and not value.strip()):
            missing_fields.append(field_name)
    return missing_fields


def parse_quantity_string(quantity_string: str) -> Optional[float]:
    """
    Parse a quantity string into a float value.
    Handles fractions (e.g., "1/2", "3/4"), mixed numbers (e.g., "2 1/2")
    and decimal numbers.

    Args:
        quantity_string: String representation of a quantity

    Returns:
        Float value or None if parsing fails
    """
    if not quantity_string or quantity_string.strip() == "":
        return 0.0

    quantity_string = str(quantity_string).strip()

    try:
        # Handle mixed numbers like "2 1/2"
        parts = quantity_string.split()
        if len(parts) == 2 and "/" in parts[1]:
            return float(Fraction(parts[0]) + Fraction(parts[1]))
        # Handle fractions
        if "/" in quantity_string:
            return float(Fraction(quantity_string))
        # Handle regular floats/ints
        return float(quantity_string)
    except (ValueError, ZeroDivisionError):
        return None


def format_quantity(quantity: Optional[float]) -> str:
    """Format a quantity for display: 2.0 -> "2", 21.5 -> "21.5", 1/3 -> "0.33"."""
    if quantity is None:
        return ""
    return f"{float(quantity):.2f}".rstrip("0").rstrip(".")


def parse_simple_ingredient(ingredient_text: str) -> List[Dict[str, str]]:
    """
    Basic ingredient parser used for manual ingredient entry fallbacks.

    Returns:
        List of parsed ingredient dicts with quantity, measurement, and ingredient_name.
    """
    import re

    ingredient_text = ingredient_text.strip()
    if not ingredient_text:
        return []

    pattern = r"^(\d+(?:\s+\d+/\d+|/\d+|\.\d+)?)\s+(\w+)\s+(.*)"
    match = re.match(pattern, ingredient_text)
    if match:
        quantity, measurement, ingredient_name = match.groups()
        return [
            {
                "quantity": quantity.strip(),
                "measurement": measurement.strip(),
                "ingredient_name": ingredient_name.strip(),
            }
        ]

    # Default fallback (treat the text as a single unit)
    return [
        {
            "quantity": "1",
            "measurement": "unit",
            "ingredient_name": ingredient_text,
        }
    ]


def is_valid_float(value: str) -> bool:
    """Check if a value can be converted to float."""
    try:
        float(value)
        return True
    except (ValueError, TypeError):
        return False


def get_household_kroger_user(household: Optional[Any], current_user: Any) -> Any:
    """
    Get the Kroger-connected user for a household.

    Args:
        household: Household object or None
        current_user: Current logged-in user

    Returns:
        User object with Kroger credentials, or current_user if no household Kroger user is set
    """
    if household and household.kroger_user_id:
        from models import User
        return User.query.get(household.kroger_user_id)
    return current_user


def validate_kroger_connection(kroger_user) -> Tuple[bool, Optional[str]]:
    """
    Validate that a user has a valid Kroger connection.

    Args:
        kroger_user: User object to check for Kroger credentials

    Returns:
        Tuple of (is_valid, error_message)
    """
    if not kroger_user:
        return False, "User not found"
    if not kroger_user.oauth_token:
        return False, "Please connect a Kroger account first"
    return True, None


def render_email(template_name: str, **context: Any) -> str:
    """
    Render an HTML email from templates/emails/ with the shared values
    every email layout needs (support address and app link).
    """
    from flask import current_app, has_request_context, render_template, request

    context.setdefault(
        "support_email",
        current_app.config.get("MAIL_DEFAULT_SENDER") or "support@autocart.com",
    )
    if "app_url" not in context:
        context["app_url"] = request.url_root if has_request_context() else "/"
    return render_template(template_name, **context)


# Shared by the invitation and welcome emails so their feature tours stay in
# step: (icon, heading, [(feature, description), ...])
FEATURE_TOUR = [
    (
        "📖",
        "Recipes",
        [
            ('Import from any URL', "AI reads the recipe page and saves the ingredients, so you don't retype anything"),
            ('Add by hand', 'Type or paste an ingredient list and Auto-Cart sorts out quantities and units'),
            ('Notes and sources', 'Keep your tweaks and a link back to the original'),
            ('Similar Recipes', "Get ideas for meals that reuse ingredients you're already buying, so your list stays short"),
        ],
    ),
    (
        "📅",
        "Meal Planning",
        [
            ('Weekly planner', 'Plan breakfast, lunch, and dinner across the week'),
            ('Assign cooks', 'Put one or more people on each meal, and they get notified'),
            ('Custom meals', 'Add "takeout" or "leftovers" without needing a recipe'),
            ('Helpful reminders', 'A daily summary of plan changes and a Sunday evening nudge to plan the week ahead (you can turn either off)'),
        ],
    ),
    (
        "🛍️",
        "Shopping",
        [
            ('One smart list', 'Matching ingredients are combined ("1 cup milk" + "2 cups milk" = "3 cups milk")'),
            ('Edit anything', 'Change quantities, units, or names right in the list, or add extra items'),
            ('Kroger cart export', 'Connect your Kroger account and fill your pickup or delivery cart in one click'),
            ('Shopping Mode', 'A live checklist for the store that the whole household can shop from at once'),
            ('Email your list', "Send it to anyone, even if they don't use Auto-Cart"),
        ],
    ),
    (
        "👨‍👩‍👧",
        "Households",
        [
            ('Share with your people', 'Family, roommates, or a vacation home each get their own recipes, plans, and lists'),
            ('Real-time sync', 'When someone edits a recipe or checks off an item, everyone sees it right away'),
            ('Belong to more than one', 'Switch between households whenever you need to'),
        ],
    ),
    (
        "🗣️",
        "Hands-Free and On the Go",
        [
            ('Alexa', 'Enable the Auto-Cart skill and say "Alexa, tell auto pantry to add eggs" to update your list hands-free'),
            ('Works great on your phone', 'Add Auto-Cart to your home screen and it opens like an app'),
        ],
    ),
]


def _feature_tour_text() -> str:
    """Plain-text version of the feature tour."""
    lines = ["A CLOSER LOOK AT WHAT YOU CAN DO", ""]
    for _icon, heading, items in FEATURE_TOUR:
        lines.append(heading.upper())
        lines.extend(f"• {feature} - {text}" for feature, text in items)
        lines.append("")
    return "\n".join(lines)


def _steps_text(steps: List[Tuple[str, str]]) -> str:
    """Plain-text version of the numbered "Get Started" steps."""
    lines = [f"{n}. {title} {text}" for n, (title, text) in enumerate(steps, start=1)]
    return "GET STARTED IN 3 STEPS\n" + "\n".join(lines)


def send_generic_invitation_email(
    recipient_email: str,
    recipient_name: Optional[str] = None,
    sender_name: Optional[str] = None,
) -> None:
    """
    Send a generic invitation email about Auto-Cart.

    Args:
        recipient_email: Email address of the recipient
        recipient_name: Optional name of the recipient for personalization
        sender_name: Optional name of the sender for personalization
    """
    from flask import request, current_app
    from flask_mail import Message
    from extensions import mail
    from logging_config import logger

    base_url = request.url_root.rstrip("/")
    register_url = f"{base_url}/register"
    response_email = (
        current_app.config.get("MAIL_DEFAULT_SENDER") or "support@autocart.com"
    )

    greeting = f"Hi {recipient_name}" if recipient_name else "Hi there"
    if sender_name:
        opening_line = f"{sender_name} wanted to share Auto-Cart with you - it's a free web app for organizing recipes, planning meals, and managing pantry lists. It's been a game-changer for keeping the kitchen organized!"
    else:
        opening_line = "I wanted to share Auto-Cart with you - it's a free web app I've been using to organize recipes, plan meals, and manage pantry lists. It's been a game-changer for keeping my kitchen organized!"

    steps = [
        ("Add your recipes.", "Paste a link from any recipe site and Auto-Cart pulls out the ingredients for you, or type in a family favorite."),
        (
            "Plan your week.",
            'Drop recipes (or simple meals like "leftovers") onto the meal planner '
            "and choose who's cooking.",
        ),
        ("Shop.", "Auto-Cart builds one combined list from the whole week. Send it to your Kroger cart in one click, or take it to the store in Shopping Mode."),
    ]

    subject = "Check out Auto-Cart - Your Kitchen's New Best Friend!"

    html_body = render_email(
        "emails/invite.html",
        greeting=greeting,
        opening_line=opening_line,
        steps=steps,
        feature_tour=FEATURE_TOUR,
        register_url=register_url,
    )

    text_body = f"""
{greeting}!

{opening_line}

{_steps_text(steps)}

Try Auto-Cart free at: {register_url}
(No credit card required!)

{_feature_tour_text()}
Create your free account: {register_url}

---
This invitation was sent from Auto-Cart
Questions? Reply to {response_email}
    """

    msg = Message(
        subject=subject, recipients=[recipient_email], html=html_body, body=text_body
    )

    mail.send(msg)
    logger.info(f"Generic invitation email sent to {recipient_email}")


def send_welcome_email(user: Any) -> None:
    """
    Send the welcome email a person gets right after creating an account.

    Args:
        user: The newly registered User (needs .email and .username)
    """
    from flask import request, current_app
    from flask_mail import Message
    from extensions import mail
    from logging_config import logger

    app_url = request.url_root.rstrip("/") + "/"
    response_email = (
        current_app.config.get("MAIL_DEFAULT_SENDER") or "support@autocart.com"
    )

    greeting = f"Hi {user.username}" if user.username else "Hi there"

    steps = [
        ("Set up your household.", "Create a new household, or join one a family member or roommate already started, so you can share recipes, plans, and lists."),
        ("Add your recipes.", "Paste a link from any recipe site and Auto-Cart pulls out the ingredients for you, or type in a family favorite."),
        ("Plan and shop.", "Drop recipes onto the meal planner and Auto-Cart builds one combined list from the whole week. Send it to your Kroger cart in one click, or take it to the store in Shopping Mode."),
    ]

    subject = "Welcome to Auto-Cart - here's how to get started"

    html_body = render_email(
        "emails/welcome.html",
        greeting=greeting,
        steps=steps,
        feature_tour=FEATURE_TOUR,
        app_url=app_url,
    )

    text_body = f"""
{greeting}!

Thanks for creating your Auto-Cart account. You're all set to start organizing recipes, planning meals, and building your shopping list in one place. Here's the quickest way to get going.

{_steps_text(steps)}

Open Auto-Cart: {app_url}

{_feature_tour_text()}
Have a question or an idea? Just reply to this email, we'd love to hear from you.

---
You're receiving this because you created an Auto-Cart account.
Questions? Reply to {response_email}
    """

    msg = Message(
        subject=subject, recipients=[user.email], html=html_body, body=text_body
    )

    mail.send(msg)
    logger.info(f"Welcome email sent to user {user.id}")
