"""
Android widget blueprint.

The widget runs inside HTTP Shortcuts, a free Android app that can show text on
the home screen. Household Settings gives each member a setup file for it with
their own code inside. That code can only read the few lines the widget shows.
"""

import hashlib
import json
import secrets
import uuid
from datetime import timedelta
from typing import Any

from flask import Blueprint, Response, flash, g, redirect, request, url_for
from sqlalchemy.orm import joinedload

from extensions import db, limiter
from models import HouseholdMember, MealPlanEntry, WidgetConnection
from utils import get_est_date, get_est_now, require_login

widget_bp = Blueprint("widget", __name__)

REFRESH_MINUTES = 30
DAYS_SHOWN = 7


def _hash(code: str) -> str:
    # The code is long and random, so a plain hash is enough
    return hashlib.sha256(code.encode()).hexdigest()


def new_widget_code(household_id: int, user_id: int) -> str:
    """Make a code for this person, replacing any earlier one."""
    code = secrets.token_urlsafe(32)
    db.session.merge(
        WidgetConnection(
            household_id=household_id,
            user_id=user_id,
            code_hash=_hash(code),
            created_at=get_est_now(),
        )
    )
    db.session.commit()
    return code


def _setup_file(household: Any, code: str) -> dict[str, Any]:
    """An HTTP Shortcuts import file: one shortcut that fetches the text on a
    timer, one for tapping the widget, and the variable the widget shows."""
    site = url_for("main.homepage", _external=True)

    def make_id(part: str) -> str:
        # The same every time, so importing again updates instead of duplicating
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{site}widget/{household.id}/{part}"))

    variable = f"autocart_{household.id}"
    refresh_id = make_id("refresh")
    quiet = {"successOutput": "none", "failureOutput": "none"}
    return {
        "version": 92,
        "compatibilityVersion": 90,
        "categories": [
            {
                "id": make_id("category"),
                "name": f"Auto-Cart: {household.name}",
                "shortcuts": [
                    {
                        "id": refresh_id,
                        "name": "Refresh Auto-Cart",
                        "method": "GET",
                        "url": url_for("widget.text", _external=True),
                        "authentication": "bearer",
                        "authToken": code,
                        "acceptCookies": False,
                        "launcherShortcut": False,
                        "excludeFromHistory": True,
                        "repetitionInterval": REFRESH_MINUTES,
                        "responseHandling": quiet,
                        "codeOnSuccess": f"setVariable('{variable}', response.body);",
                        # With no signal the last text stays, showing its time
                        "codeOnFailure": (
                            "if (response && response.statusCode === 401) {"
                            f" setVariable('{variable}', 'Disconnected. Set the widget"
                            " up again in Auto-Cart.'); }"
                        ),
                    },
                    {
                        "id": make_id("open"),
                        "name": "Open Auto-Cart",
                        "executionType": "scripting",
                        "launcherShortcut": False,
                        "responseHandling": quiet,
                        "codeOnPrepare": (
                            f"enqueueShortcut('{refresh_id}');\nopenUrl({json.dumps(site)});"
                        ),
                    },
                ],
            }
        ],
        "variables": [
            {
                "id": make_id("text"),
                "key": variable,
                "type": "constant",
                "value": "Tap to load",
                "isMultiline": True,
            }
        ],
    }


def _widget_text(household_id: int) -> str:
    """A line for each day's dinner, starting today."""
    today = get_est_date()
    dinners = {today + timedelta(days=i): [] for i in range(DAYS_SHOWN)}
    entries = (
        MealPlanEntry.query.options(joinedload(MealPlanEntry.recipe))
        .filter(
            MealPlanEntry.household_id == household_id,
            MealPlanEntry.date.in_(dinners),
            db.or_(MealPlanEntry.meal_type == "dinner", MealPlanEntry.meal_type.is_(None)),
        )
        .order_by(MealPlanEntry.id)
    )
    for entry in entries:
        dinners[entry.date].append(entry.meal_name)
    lines = [
        f"{'Today' if day == today else day.strftime('%a')}: {' + '.join(names) or '–'}"
        for day, names in dinners.items()
    ]
    lines.append(f"Updated {get_est_now().strftime('%I:%M %p').lstrip('0')}")
    return "\n".join(lines)


@widget_bp.route("/api/widget")
@limiter.limit("120 per hour")  # phones on one Wi-Fi share an address
def text() -> Any:
    """The widget's text. A browser login doesn't count here."""
    scheme, _, code = request.headers.get("Authorization", "").partition(" ")
    connection = None
    if scheme.lower() == "bearer" and code:
        connection = WidgetConnection.query.filter_by(code_hash=_hash(code.strip())).first()
    # They must still be in the household
    if not connection or not HouseholdMember.query.filter_by(
        household_id=connection.household_id, user_id=connection.user_id
    ).first():
        return Response("This widget isn't connected.", 401, mimetype="text/plain")
    response = Response(_widget_text(connection.household_id), mimetype="text/plain")
    response.headers["Cache-Control"] = "no-store"
    return response


@widget_bp.route("/household/widget/connect", methods=["POST"])
@require_login
def connect() -> Any:
    """Download a setup file holding a fresh code."""
    if not g.household:
        return redirect(url_for("main.create_household"))
    setup = _setup_file(g.household, new_widget_code(g.household.id, g.user.id))
    response = Response(json.dumps(setup, indent=2), mimetype="application/json")
    response.headers["Content-Disposition"] = 'attachment; filename="auto-cart-widget.json"'
    response.headers["Cache-Control"] = "no-store"
    return response


@widget_bp.route("/household/widget/disconnect", methods=["POST"])
@require_login
def disconnect() -> Any:
    """Stop this person's widget code from working."""
    if g.household:
        WidgetConnection.query.filter_by(
            household_id=g.household.id, user_id=g.user.id
        ).delete()
        db.session.commit()
        flash("Widget disconnected", "success")
    return redirect(url_for("main.household_settings"))
