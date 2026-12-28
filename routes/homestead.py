"""
Homestead API blueprint.

Homestead is the family's wall dashboard, a separate app. It signs in with a
connection code made in Household Settings, and can only see and change that
household's meals and pantry lists. Every change returns the fresh state.
"""

import hashlib
import secrets
from datetime import date, datetime, timedelta
from typing import Any, Optional

from flask import Blueprint, g, jsonify, request
from sqlalchemy.orm import joinedload

from extensions import db, limiter
from logging_config import logger
from models import (
    GroceryList,
    GroceryListItem,
    HomesteadConnection,
    HouseholdMember,
    MealPlanChange,
    MealPlanEntry,
    Recipe,
)
from routes.meal_plan import email_assigned_cooks, remove_meal_plan_entry
from routes.recipes import add_ingredients
from utils import format_quantity, get_est_date, get_est_now

homestead_bp = Blueprint("homestead", __name__, url_prefix="/api/homestead")

DAYS_SHOWN = 7
MEAL_TYPES = ("breakfast", "lunch", "dinner", "snack")


def _hash(code: str) -> str:
    # The code is long and random, so a plain hash is enough
    return hashlib.sha256(code.encode()).hexdigest()


def new_connection_code(household_id: int, user_id: int) -> str:
    """Make a code for the household, replacing any earlier one. Only its hash
    is stored, so it can be shown just this once."""
    code = secrets.token_urlsafe(32)
    db.session.merge(
        HomesteadConnection(
            household_id=household_id,
            user_id=user_id,
            code_hash=_hash(code),
            created_at=get_est_now(),
        )
    )
    db.session.commit()
    return code


@homestead_bp.before_request
def require_code() -> Any:
    """Find the household from the code. A browser login doesn't count here."""
    g.user = g.household = g.household_member = g.grocery_list = None
    scheme, _, code = request.headers.get("Authorization", "").partition(" ")
    connection = None
    if scheme.lower() == "bearer" and code:
        connection = HomesteadConnection.query.filter_by(
            code_hash=_hash(code.strip())
        ).first()
    # The person who connected it must still be in the household
    membership = connection and HouseholdMember.query.filter_by(
        household_id=connection.household_id, user_id=connection.user_id
    ).first()
    if not membership:
        return jsonify({"error": "Homestead isn't connected to Auto-Cart."}), 401
    g.user = membership.user
    g.household = membership.household
    g.household_member = membership
    g.grocery_list = _pick_list()
    return None


def _pick_list() -> GroceryList:
    """The list Homestead asked for, or the one used most recently."""
    lists = GroceryList.query.filter_by(household_id=g.household.id)
    asked = request.args.get("list", type=int)
    chosen = lists.filter_by(id=asked).first() if asked else None
    if not chosen:
        chosen = lists.order_by(GroceryList.last_modified_at.desc()).first()
    if not chosen:
        chosen = GroceryList(
            household_id=g.household.id,
            user_id=g.user.id,
            created_by_user_id=g.user.id,
            name="Household Pantry List",
            status="planning",
        )
        db.session.add(chosen)
        db.session.commit()
    return chosen


def _amount(ingredient: Any) -> str:
    """Quantity and unit as shown on the list; a plain "1 unit" shows nothing."""
    quantity = format_quantity(ingredient.quantity) if ingredient.quantity else ""
    if (ingredient.measurement or "unit") == "unit":
        return "" if quantity == "1" else quantity
    return f"{quantity} {ingredient.measurement}".strip()


def _household_recipes() -> Any:
    # Not people's private recipes: the dashboard is shared
    return Recipe.query.filter_by(household_id=g.household.id)


def _members() -> list:
    """The household's people, who can be given a meal to cook."""
    rows = HouseholdMember.query.filter_by(household_id=g.household.id)
    return sorted((row.user for row in rows), key=lambda user: user.username.lower())


def _build_state() -> dict[str, Any]:
    today = get_est_date()
    days = {today + timedelta(days=i): [] for i in range(DAYS_SHOWN)}
    entries = MealPlanEntry.query.options(joinedload(MealPlanEntry.recipe)).filter(
        MealPlanEntry.household_id == g.household.id,
        MealPlanEntry.date.in_(days),
    )
    for entry in entries:
        days[entry.date].append(
            {
                "id": entry.id,
                "name": entry.meal_name,
                "type": entry.meal_type or "dinner",
                "cooks": [cook.username for cook in entry.assigned_cooks],
                "notes": entry.notes or "",
            }
        )

    items = (
        GroceryListItem.query.options(joinedload(GroceryListItem.recipe_ingredient))
        .filter_by(grocery_list_id=g.grocery_list.id)
        .order_by(GroceryListItem.id)
        .all()
    )
    lists = GroceryList.query.filter_by(household_id=g.household.id).order_by(
        GroceryList.name, GroceryList.id
    )

    def meal_order(meal: dict) -> tuple:
        kind = meal["type"]
        return (MEAL_TYPES.index(kind) if kind in MEAL_TYPES else 99, meal["id"])

    return {
        "today": today.isoformat(),
        "days": [
            {"date": day.isoformat(), "meals": sorted(meals, key=meal_order)}
            for day, meals in days.items()
        ],
        "members": [{"id": user.id, "name": user.username} for user in _members()],
        "lists": [{"id": row.id, "name": row.name} for row in lists],
        "list": {
            "id": g.grocery_list.id,
            "name": g.grocery_list.name,
            "items": [
                {
                    "id": item.id,
                    "name": item.recipe_ingredient.ingredient_name,
                    "amount": _amount(item.recipe_ingredient),
                    "checked": bool(item.completed),
                }
                for item in items
                if item.recipe_ingredient
            ],
        },
    }


def _body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _parse_date(value: Any) -> Optional[date]:
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").date()
    except ValueError:
        return None


@homestead_bp.route("/state")
def state() -> Any:
    """Seven days of meals and the pantry list."""
    return jsonify(_build_state())


@homestead_bp.route("/recipes")
def recipes() -> Any:
    """Recipe names for the add-a-meal picker."""
    rows = _household_recipes().order_by(Recipe.name.asc()).all()
    return jsonify([{"id": recipe.id, "name": recipe.name} for recipe in rows])


@homestead_bp.route("/items", methods=["POST"])
@limiter.limit("10 per minute")  # each one asks Claude to read the text
def add_item() -> Any:
    """Add to the pantry list, with the same parsing and merging as the site."""
    response, status = add_ingredients(str(_body().get("text") or "").strip()[:500])
    if status != 200:
        return response, status
    return jsonify(_build_state())


@homestead_bp.route("/items/<int:item_id>", methods=["POST"])
def check_item(item_id: int) -> Any:
    """Set an item's checkmark. Sets rather than toggles, so two people tapping
    the same item on different screens can't undo each other."""
    checked = _body().get("checked")
    if not isinstance(checked, bool):
        return jsonify({"error": "checked must be true or false"}), 400
    item = GroceryListItem.query.filter_by(
        id=item_id, grocery_list_id=g.grocery_list.id
    ).first()
    # Already gone (someone finished shopping): the fresh state explains it
    if item and item.completed != checked:
        item.completed = checked
        item.completed_by_user_id = g.user.id if checked else None
        item.completed_at = get_est_now() if checked else None
        g.grocery_list.last_modified_by_user_id = g.user.id
        db.session.commit()
    return jsonify(_build_state())


@homestead_bp.route("/meals", methods=["POST"])
def add_meal() -> Any:
    """Plan a meal from a recipe or a typed name, with any cooks."""
    data = _body()
    day = _parse_date(data.get("date"))
    meal_type = data.get("type")
    name = str(data.get("name") or "").strip()[:200]
    recipe_id = data.get("recipe_id")
    recipe = None
    if recipe_id is not None:
        if isinstance(recipe_id, int):
            recipe = _household_recipes().filter_by(id=recipe_id).first()
        if not recipe:
            return jsonify({"error": "That recipe is no longer available."}), 404
    if not day or meal_type not in MEAL_TYPES or not (recipe or name):
        return jsonify({"error": "Pick a recipe or type a meal name."}), 400
    cook_ids = data.get("cook_ids") or []
    members = {user.id: user for user in _members()}
    if not isinstance(cook_ids, list) or any(
        not isinstance(cook_id, int) or cook_id not in members for cook_id in cook_ids
    ):
        return jsonify({"error": "That cook is no longer in the household."}), 400
    cooks = [members[cook_id] for cook_id in dict.fromkeys(cook_ids)]

    entry = MealPlanEntry(
        household_id=g.household.id,
        recipe=recipe,
        custom_meal_name=None if recipe else name,
        date=day,
        meal_type=meal_type,
        assigned_cook_user_id=cooks[0].id if cooks else None,
    )
    db.session.add(entry)
    for cook in cooks:
        entry.assigned_cooks.append(cook)
    # Feeds the daily summary email, like changes made on the Meal Plan page
    db.session.add(
        MealPlanChange(
            household_id=g.household.id,
            change_type="added",
            meal_name=entry.meal_name,
            meal_date=day,
            meal_type=meal_type,
            changed_by_user_id=g.user.id,
        )
    )
    db.session.commit()
    logger.info("Meal planned from Homestead for %s", day)
    email_assigned_cooks(entry, cooks)
    return jsonify(_build_state())


@homestead_bp.route("/meals/<int:entry_id>", methods=["DELETE"])
def delete_meal(entry_id: int) -> Any:
    """Remove a meal; assigned cooks get the usual email."""
    entry = MealPlanEntry.query.filter_by(
        id=entry_id, household_id=g.household.id
    ).first()
    if entry:
        remove_meal_plan_entry(entry)
    return jsonify(_build_state())
