"""Alexa Skill API endpoints for Auto-Cart.

This module exposes endpoints that the Alexa skill calls to:
- Add items to a pantry list
- Read the current pantry list

Requests are authenticated via an access token that is stored on the User
model as ``alexa_access_token`` and configured from the profile screen.

The target pantry list is chosen per-user based on their configured
Alexa default list or their most recent planning list across households.
"""

import re
from datetime import datetime
from typing import Optional
from functools import wraps

from flask import Blueprint, request, jsonify, current_app

from models import (
    db,
    User,
    GroceryList,
    RecipeIngredient,
    GroceryListItem,
    _CANONICAL_MEASUREMENTS,
    _normalize_ingredient_name,
    _normalize_measurement,
)
from alexa_verification import AlexaVerificationError, verify_request_signature
from utils import format_quantity, get_est_now, parse_quantity_string
from logging_config import logger


alexa_bp = Blueprint("alexa", __name__, url_prefix="/api/alexa")

ALEXA_EMPTY_LIST_TEXT = (
    "Your pantry list is empty. You can add items by saying, "
    "Alexa, ask auto pantry to add milk."
)
ALEXA_ADD_ITEM_REPROMPT = "Try saying add bananas."
ALEXA_WELCOME_TEXT = (
    "Welcome to Auto-Cart. You can say add bananas, or ask me to read your pantry list."
)
ALEXA_HELP_TEXT = (
    "You can ask me to add an item, like say add bananas, or ask what is on "
    "my pantry list."
)
ALEXA_FALLBACK_TEXT = (
    "I can add items and read your pantry list. Try saying add bananas."
)


def verify_alexa_request(f):
    """Reject any request that Alexa didn't send.

    Amazon requires these checks before a skill can be certified:

    * The request is signed by Amazon's ``echo-api.amazon.com`` certificate
      (skipped only when ``ALEXA_VERIFY_SIGNATURE`` is False, as in tests)
    * The request timestamp is within 150 seconds of now

    It also rejects other skills' requests when ``ALEXA_SKILL_ID`` is set.
    Failures return HTTP 400, which is what Amazon's certification tests expect.
    """

    @wraps(f)
    def decorated_function(*args, **kwargs):
        try:
            if current_app.config.get("ALEXA_VERIFY_SIGNATURE", True):
                # The signature covers the exact bytes Alexa sent
                verify_request_signature(request.headers, request.get_data(cache=True))

            alexa_request = request.get_json() or {}

            # Verify timestamp freshness (within 150 seconds)
            timestamp_str = alexa_request.get("request", {}).get("timestamp")
            if not timestamp_str:
                logger.warning("Alexa request has no timestamp")
                return jsonify({"error": "Missing request timestamp"}), 400

            request_time = datetime.fromisoformat(timestamp_str.replace("Z", "+00:00"))
            current_time = (
                datetime.now(request_time.tzinfo)
                if request_time.tzinfo
                else get_est_now()
            )
            time_diff = abs((current_time - request_time).total_seconds())
            if time_diff > 150:
                logger.warning("Alexa request timestamp too old: %s seconds", time_diff)
                return jsonify({"error": "Request timestamp too old"}), 400

            # Verify application ID (if configured)
            expected_app_id = current_app.config.get("ALEXA_SKILL_ID")
            app_id = alexa_request.get("session", {}).get("application", {}).get(
                "applicationId"
            ) or (
                alexa_request.get("context", {})
                .get("System", {})
                .get("application", {})
                .get("applicationId")
            )
            if expected_app_id and app_id != expected_app_id:
                logger.warning("Invalid Alexa application ID: %s", app_id)
                return jsonify({"error": "Invalid application ID"}), 403

        except AlexaVerificationError as exc:
            logger.warning("Rejected unsigned or badly signed Alexa request: %s", exc)
            return jsonify({"error": "Invalid request signature"}), 400
        except Exception as exc:  # pragma: no cover - defensive
            logger.error("Error verifying Alexa request: %s", exc, exc_info=True)
            return jsonify({"error": "Invalid request format"}), 400

        return f(*args, **kwargs)

    return decorated_function


def get_user_from_access_token(access_token: Optional[str]) -> Optional[User]:
    """Look up a :class:`User` from the stored Alexa access token."""

    if not access_token:
        return None

    return User.query.filter_by(alexa_access_token=access_token).first()


def user_can_access_grocery_list(user: User, grocery_list: GroceryList) -> bool:
    """Return True if ``user`` can access ``grocery_list``.

    Rules:
    - If the list is household-scoped, the user must be a member of that
      household.
    - If it's a personal list (no household), the user must own it.
    """

    if not user or not grocery_list:
        return False

    # Household-scoped list: check user's memberships
    if grocery_list.household_id:
        for membership in user.household_memberships:
            if membership.household_id == grocery_list.household_id:
                return True
        return False

    # Personal list: must be owned by the user
    return grocery_list.user_id == user.id


def get_target_grocery_list_for_user(
    user: User,
    create_if_missing: bool = False,
) -> Optional[GroceryList]:
    """Determine which pantry list Alexa should use for this user.

    Priority:

    1. User's configured ``alexa_default_grocery_list`` (if still accessible)
    2. Most recently modified ``planning`` list from any household the user
    belongs to
    3. Most recently modified personal ``planning`` list (no household)
    4. Optionally create a new personal ``planning`` list if none exist
    """

    selected_list: Optional[GroceryList] = None

    # 1. Explicit default list configured on the user
    if getattr(user, "alexa_default_grocery_list_id", None):
        default_list = GroceryList.query.get(user.alexa_default_grocery_list_id)
        if default_list and user_can_access_grocery_list(user, default_list):
            selected_list = default_list
        else:
            logger.warning(
                "User %s has alexa_default_grocery_list_id=%s but cannot access that list; falling back.",
                user.id,
                user.alexa_default_grocery_list_id,
            )

    if not selected_list:
        # 2. Most recent planning list from any of the user's households
        household_ids = [
            m.household_id for m in user.household_memberships if m.household_id
        ]
        household_list: Optional[GroceryList] = None
        if household_ids:
            household_list = (
                GroceryList.query.filter(
                    GroceryList.household_id.in_(household_ids),
                    GroceryList.status == "planning",
                )
                .order_by(GroceryList.last_modified_at.desc())
                .first()
            )

        # 3. Most recent personal planning list (no household)
        personal_list: Optional[GroceryList] = (
            GroceryList.query.filter_by(
                user_id=user.id,
                household_id=None,
                status="planning",
            )
            .order_by(GroceryList.last_modified_at.desc())
            .first()
        )

        # Choose the newer of the household or personal planning lists
        if household_list and personal_list:
            if household_list.last_modified_at >= personal_list.last_modified_at:
                selected_list = household_list
            else:
                selected_list = personal_list
        elif household_list:
            selected_list = household_list
        elif personal_list:
            selected_list = personal_list

    # 4. Optionally create a new personal planning list if none exist
    if not selected_list and create_if_missing:
        selected_list = GroceryList(
            user_id=user.id,
            name="My Pantry List",
            status="planning",
            created_by_user_id=user.id,
            last_modified_by_user_id=user.id,
        )
        db.session.add(selected_list)
        db.session.flush()
        logger.info("Created new personal pantry list for Alexa user %s", user.id)

    return selected_list


def _link_account_response(text: str):
    """Helper to return a standard Alexa LinkAccount card response."""

    return _speech_response(text, card={"type": "LinkAccount"})


def _speech_response(
    text: str,
    should_end_session: bool = True,
    card: Optional[dict] = None,
    reprompt_text: Optional[str] = None,
):
    """Build a standard Alexa plain-text response payload."""

    response = {
        "outputSpeech": {
            "type": "PlainText",
            "text": text,
        },
        "shouldEndSession": should_end_session,
    }
    if card:
        response["card"] = card
    if reprompt_text:
        response["reprompt"] = {
            "outputSpeech": {
                "type": "PlainText",
                "text": reprompt_text,
            }
        }

    return jsonify({"version": "1.0", "response": response})


def _account_not_found_response():
    """Return a response for requests with an invalid Alexa access token."""

    return _speech_response(
        "I could not find your Auto-Cart account. Please re-link your account in the Alexa app."
    )


def _get_alexa_user(alexa_request):
    """Resolve the linked user from the Alexa request or return an Alexa response."""

    access_token = alexa_request.get("session", {}).get("user", {}).get(
        "accessToken"
    ) or (
        alexa_request.get("context", {})
        .get("System", {})
        .get("user", {})
        .get("accessToken")
    )
    if not access_token:
        return None, _link_account_response(
            "Please link your Auto-Cart account in the Alexa app to use this skill."
        )

    user = get_user_from_access_token(access_token)
    if not user:
        return None, _account_not_found_response()

    return user, None


def _resolved_slot_value(slot: Optional[dict]) -> Optional[str]:
    """Return a slot's canonical entity value when Alexa matched one, else what was said.

    For the MEASUREMENT type this turns "pounds" or "lbs" into "lb".
    """

    if not slot:
        return None
    authorities = (slot.get("resolutions") or {}).get("resolutionsPerAuthority") or []
    for authority in authorities:
        if (authority.get("status") or {}).get("code") == "ER_SUCCESS_MATCH":
            values = authority.get("values") or []
            if values:
                return values[0].get("value", {}).get("name")
    return slot.get("value")


def _parse_spoken_quantity(quantity_raw) -> float:
    """Turn an AMAZON.NUMBER slot value into a positive quantity (default 1).

    Alexa sends "?" when it heard a number it couldn't resolve.
    """

    text = str(quantity_raw).strip() if quantity_raw is not None else ""
    if not text or text == "?":
        return 1.0
    quantity = parse_quantity_string(text)
    if quantity is None or quantity <= 0:
        return 1.0
    return quantity


# Grocery units the voice model can hear that recipes don't use. Recipe units
# (lb, cup, ...) come from _CANONICAL_MEASUREMENTS; these are Alexa-only, so
# "a gallon of milk" is stored as "1 gallon milk", not "1 unit gallon milk".
_ALEXA_GROCERY_UNITS = {
    "gallon": "gallon", "gallons": "gallon", "gal": "gallon",
    "quart": "quart", "quarts": "quart", "qt": "quart",
    "pint": "pint", "pints": "pint", "pt": "pint",
    "dozen": "dozen", "dozens": "dozen",
    "bag": "bag", "bags": "bag",
    "box": "box", "boxes": "box",
    "bottle": "bottle", "bottles": "bottle",
    "jar": "jar", "jars": "jar",
    "carton": "carton", "cartons": "carton",
    "bunch": "bunch", "bunches": "bunch",
    "loaf": "loaf", "loaves": "loaf",
    "package": "package", "packages": "package",
}
_ALEXA_UNIT_PLURALS = {"box": "boxes", "bunch": "bunches", "dozen": "dozen", "loaf": "loaves"}


def _alexa_measurement(measurement_text: str) -> Optional[str]:
    """Canonical unit for what Alexa heard, or None if it isn't a unit we know."""
    lowered = measurement_text.strip().lower()
    if lowered in _ALEXA_GROCERY_UNITS:
        return _ALEXA_GROCERY_UNITS[lowered]
    measurement = _normalize_measurement(lowered)
    return measurement if measurement in _CANONICAL_MEASUREMENTS else None


def _item_match_key(ingredient_name: str) -> str:
    """Compare names so "banana"/"bananas" and "berry"/"berries" match.

    Only used for matching, never shown, so it only needs to map singular and
    plural forms of the same word together.
    """
    words = _normalize_ingredient_name(ingredient_name).split()
    if not words:
        return ""
    word = words[-1]
    if len(word) > 3 and word.endswith("ies"):
        word = word[:-3] + "y"
    elif word.endswith(("oes", "ches", "shes", "xes", "sses")):
        word = word[:-2]
    elif word.endswith("s") and not word.endswith(("ss", "us", "is")):
        word = word[:-1]
    if word.endswith("ie"):  # cookie/cookies -> cooky either way
        word = word[:-2] + "y"
    return " ".join(words[:-1] + [word])


def _speech_phrase(quantity, measurement: Optional[str], name: str) -> str:
    """Phrase an item for Alexa: "milk", "6 bananas", "2 gallons of milk"."""
    spoken_quantity = format_quantity(quantity) if quantity else ""
    measurement = (measurement or "").strip()
    if spoken_quantity and measurement and measurement != "unit":
        if spoken_quantity != "1" and measurement in _ALEXA_GROCERY_UNITS.values():
            measurement = _ALEXA_UNIT_PLURALS.get(measurement, measurement + "s")
        return f"{spoken_quantity} {measurement} of {name}"
    if spoken_quantity and spoken_quantity != "1":
        return f"{spoken_quantity} {name}"
    return name


_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
}
_NUMBER_PATTERN = r"(?:\d+|" + "|".join(_NUMBER_WORDS) + ")"

# Phrases whose "and" is part of one item (or one number), not a separator
_KEEP_TOGETHER_RE = re.compile(
    r"\b(?:"
    r"half and half"
    r"|mac(?:aroni)? and cheese"
    r"|pork and beans"
    r"|franks and beans"
    r"|sweet and sour"
    r"|hot and sour"
    r"|cookies and cream"
    r"|bread and butter pickles?"
    r"|oil and vinegar dressing"
    r"|(?:salt and vinegar|salt and pepper|sour cream and onion)(?: potato)? (?:chips|crisps)"
    r"|m and m'?s?"
    r"|a and w"
    r"|ben and jerry'?s"
    r"|arm and hammer"
    r"|head and shoulders"
    rf"|{_NUMBER_PATTERN} and a half"
    r")(?!\w)",
    re.IGNORECASE,
)
_ITEM_SEPARATOR_RE = re.compile(r"\s*,\s*(?:and\s+)?|\s+(?:and|&)\s+", re.IGNORECASE)


def _split_spoken_items(item_text: str) -> list:
    """Split "pork and beef" into ["pork", "beef"], keeping "mac and cheese" whole."""
    protected = _KEEP_TOGETHER_RE.sub(
        lambda match: match.group(0).replace(" ", "\0"), item_text
    )
    parts = (part.replace("\0", " ").strip() for part in _ITEM_SEPARATOR_RE.split(protected))
    return [part for part in parts if part]


def _parse_spoken_item(text: str) -> tuple:
    """Split "three pounds of beef" into (quantity, measurement, name).

    Alexa only fills the quantity and unit slots once per phrase, so amounts for
    the other items in "two onions and three pounds of beef" stay in the text.
    """
    words = text.split()
    lowered = [word.lower() for word in words]
    quantity = None
    counted = False
    index = 0

    if re.fullmatch(_NUMBER_PATTERN, lowered[0]):
        quantity = float(_NUMBER_WORDS.get(lowered[0]) or lowered[0])
        counted = True
        index = 1
        if lowered[1:4] == ["and", "a", "half"]:
            quantity += 0.5
            index = 4
    elif lowered[0] == "half" and lowered[1:2] in (["a"], ["an"]):
        quantity = 0.5
        counted = True
        index = 2
    elif lowered[0] in {"a", "an", "some"}:
        index = 1

    measurement = None
    if index < len(words) and _alexa_measurement(lowered[index]):
        has_of = lowered[index + 1:index + 2] == ["of"]
        name_start = index + (2 if has_of else 1)
        # Without a number or "of", it may be part of the name: "a can opener"
        if name_start < len(words) and (counted or has_of or lowered[index] == "dozen"):
            measurement = lowered[index]
            index = name_start

    name = " ".join(words[index:])
    if not name:  # Just a number or "a": leave what was said alone
        return None, None, text
    return quantity, measurement, name


def _build_alexa_ingredients(
    item_text: str,
    quantity_raw: Optional[str],
    measurement_slot: Optional[str],
) -> list:
    """Build one ingredient per item said. Alexa's slots describe the first one."""
    parts = _split_spoken_items(item_text)
    ingredients = []
    for position, part in enumerate(parts):
        quantity, measurement, name = quantity_raw, measurement_slot, part
        has_slots = position == 0 and (quantity_raw or measurement_slot)
        if len(parts) > 1 and not has_slots:
            quantity, measurement, name = _parse_spoken_item(part)
        ingredient = _build_alexa_ingredient(name, quantity, measurement)
        if ingredient["ingredient_name"]:
            ingredients.append(ingredient)
    return ingredients


def _join_for_speech(phrases: list) -> str:
    """Join phrases as "a", "a and b" or "a, b, and c"."""
    if len(phrases) <= 2:
        return " and ".join(phrases)
    return ", ".join(phrases[:-1]) + f", and {phrases[-1]}"


def _build_alexa_ingredient(
    item_name: str,
    quantity_raw: Optional[str],
    measurement_slot: Optional[str],
) -> dict:
    """Build a normalized ingredient from Alexa's slots without calling the AI.

    Alexa has already split "two pounds of onions" into quantity, measurement and
    item, so a deterministic parse keeps the response well inside Alexa's
    8-second timeout.
    """

    quantity = _parse_spoken_quantity(quantity_raw)
    measurement_text = (measurement_slot or "").strip()
    measurement = _alexa_measurement(measurement_text) if measurement_text else "unit"
    name_text = item_name
    if measurement is None:
        # A word we don't know as a unit: keep it in the name, count as units
        name_text = f"{measurement_text} {item_name}"
        measurement = "unit"

    ingredient_name = _normalize_ingredient_name(name_text)[:40]
    return {
        "quantity": quantity,
        "measurement": measurement,
        "ingredient_name": ingredient_name,
    }


def _add_ingredient_to_list(grocery_list: GroceryList, user: User, ingredient: dict):
    """Add an ingredient to the list, summing into a matching unchecked item.

    The caller commits, so a phrase with several items is saved all or nothing.
    """

    for list_item in grocery_list.items:
        existing = list_item.recipe_ingredient
        if (
            not list_item.completed
            and existing is not None
            and existing.recipe_id is None
            and _item_match_key(existing.ingredient_name)
            == _item_match_key(ingredient["ingredient_name"])
            and _normalize_measurement(existing.measurement) == ingredient["measurement"]
        ):
            existing.quantity = (existing.quantity or 0) + ingredient["quantity"]
            # "add a banana" then "add 6 bananas": show the plural for counts above one
            if (
                ingredient["measurement"] == "unit"
                and existing.quantity != 1
                and ingredient["ingredient_name"].endswith("s")
            ):
                existing.ingredient_name = ingredient["ingredient_name"]
            break
    else:
        recipe_ingredient = RecipeIngredient(
            ingredient_name=ingredient["ingredient_name"],
            quantity=ingredient["quantity"],
            measurement=ingredient["measurement"],
        )
        db.session.add(recipe_ingredient)
        db.session.flush()
        db.session.add(
            GroceryListItem(
                grocery_list_id=grocery_list.id,
                recipe_ingredient_id=recipe_ingredient.id,
                added_by_user_id=user.id,
                completed=False,
            )
        )
        # Reload items so a repeat within the same phrase finds this row
        db.session.flush()
        db.session.expire(grocery_list, ["items"])

    grocery_list.last_modified_by_user_id = user.id
    grocery_list.last_modified_at = get_est_now()


def _spoken_ingredient(ingredient: dict) -> str:
    """Phrase an ingredient for Alexa to read back, e.g. "2 lb of onion"."""

    return _speech_phrase(
        ingredient["quantity"], ingredient["measurement"], ingredient["ingredient_name"]
    )


def _empty_list_response():
    """Return the standard Alexa empty pantry list response."""

    return _speech_response(ALEXA_EMPTY_LIST_TEXT)


def _format_list_item_for_speech(list_item: GroceryListItem) -> Optional[str]:
    """Return a speech-friendly phrase for a pantry list item."""

    ingredient = list_item.recipe_ingredient
    if not ingredient:
        return None

    name = (ingredient.ingredient_name or "").strip()
    if not name:
        return None

    return _speech_phrase(ingredient.quantity, ingredient.measurement, name)


def _get_spoken_item_names(unchecked_items):
    """Build speech-ready item names from list items."""

    item_names = []
    for list_item in unchecked_items:
        spoken_item = _format_list_item_for_speech(list_item)
        if spoken_item:
            item_names.append(spoken_item)
    return item_names


def _handle_add_item_request(alexa_request):
    """Add one or more items to the user's target pantry list from an Alexa request."""

    try:
        user, error_response = _get_alexa_user(alexa_request)
        if error_response:
            return error_response

        intent = alexa_request.get("request", {}).get("intent", {}) or {}
        slots = intent.get("slots", {}) or {}

        item_name = (slots.get("item", {}) or {}).get("value", "") or ""
        item_name = item_name.strip()

        quantity_raw = (slots.get("quantity", {}) or {}).get("value")
        measurement_slot = _resolved_slot_value(slots.get("measurement"))

        if not item_name:
            return _speech_response(
                "I didn't catch what item you want to add. Please try again.",
                should_end_session=False,
            )

        grocery_list = get_target_grocery_list_for_user(user, create_if_missing=True)
        if not grocery_list:
            logger.error(
                "Failed to determine or create a pantry list for Alexa user %s",
                user.id,
            )
            return _speech_response(
                "Sorry, I could not determine which pantry list to use. Please check your Alexa settings in Auto-Cart."
            )

        ingredients = _build_alexa_ingredients(
            item_name, quantity_raw, measurement_slot
        )
        if not ingredients:
            return _speech_response(
                "I didn't catch what item you want to add. Please try again.",
                should_end_session=False,
            )

        for ingredient in ingredients:
            _add_ingredient_to_list(grocery_list, user, ingredient)
        db.session.commit()

        spoken_items = _join_for_speech([_spoken_ingredient(i) for i in ingredients])
        return _speech_response(
            f"Added {spoken_items} to your Auto Cart pantry list."
        )

    except Exception as e:  # pragma: no cover - defensive
        # Alexa treats any non-200 as a broken skill, so answer with speech instead
        db.session.rollback()
        logger.error("Error adding item via Alexa: %s", e, exc_info=True)
        return _speech_response(
            "Sorry, I had trouble adding that item. Please try again."
        )


def _handle_read_list_request(alexa_request):
    """Read pantry list items aloud from an Alexa request."""

    try:
        user, error_response = _get_alexa_user(alexa_request)
        if error_response:
            return error_response

        current_list = get_target_grocery_list_for_user(
            user,
            create_if_missing=False,
        )

        if not current_list:
            return _empty_list_response()

        unchecked_items = GroceryListItem.query.filter_by(
            grocery_list_id=current_list.id,
            completed=False,
        ).all()

        if not unchecked_items:
            return _empty_list_response()

        item_names = _get_spoken_item_names(unchecked_items)

        if not item_names:
            return _empty_list_response()

        if len(item_names) == 1:
            speech_text = f"You have 1 item on your list: {item_names[0]}."
        else:
            items_text = ", ".join(item_names[:-1]) + f", and {item_names[-1]}"
            speech_text = (
                f"You have {len(item_names)} items on your list: {items_text}."
            )

        return _speech_response(speech_text)

    except Exception as e:  # pragma: no cover - defensive
        logger.error("Error reading list via Alexa: %s", e, exc_info=True)
        return _speech_response(
            "Sorry, I had trouble reading your list. Please try again."
        )


@alexa_bp.route("/webhook", methods=["POST"])
@verify_alexa_request
def alexa_webhook():
    """Primary Alexa custom-skill webhook for launch and intent dispatch."""

    alexa_request = request.get_json() or {}
    request_type = alexa_request.get("request", {}).get("type")

    if request_type == "LaunchRequest":
        return _speech_response(
            ALEXA_WELCOME_TEXT,
            should_end_session=False,
            reprompt_text=ALEXA_ADD_ITEM_REPROMPT,
        )

    if request_type == "IntentRequest":
        intent_name = (
            alexa_request.get("request", {}).get("intent", {}).get("name") or ""
        )
        if intent_name == "AddItemIntent":
            return _handle_add_item_request(alexa_request)
        if intent_name == "ReadListIntent":
            return _handle_read_list_request(alexa_request)
        if intent_name == "AMAZON.HelpIntent":
            return _speech_response(
                ALEXA_HELP_TEXT,
                should_end_session=False,
                reprompt_text=ALEXA_ADD_ITEM_REPROMPT,
            )
        if intent_name in {"AMAZON.CancelIntent", "AMAZON.StopIntent"}:
            return _speech_response("Okay, goodbye.")

        return _speech_response(
            ALEXA_FALLBACK_TEXT,
            should_end_session=False,
            reprompt_text=ALEXA_ADD_ITEM_REPROMPT,
        )

    if request_type == "SessionEndedRequest":
        return jsonify({"version": "1.0", "response": {}})

    return _speech_response(
        "Sorry, I couldn't handle that Alexa request.",
        should_end_session=True,
    )


@alexa_bp.route("/add-item", methods=["POST"])
@verify_alexa_request
def add_item():
    """Add an item to the pantry list Alexa should use for this user.

    Uses the user's configured default Alexa pantry list if set; otherwise,
    falls back to their most recently modified planning list, optionally
    creating a new personal planning list if none exist.
    """

    alexa_request = request.get_json() or {}
    return _handle_add_item_request(alexa_request)


@alexa_bp.route("/read-list", methods=["POST"])
@verify_alexa_request
def read_list():
    """Read items from the pantry list Alexa should use for this user."""

    alexa_request = request.get_json() or {}
    return _handle_read_list_request(alexa_request)
