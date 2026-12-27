"""
Kroger API integration routes blueprint.

Handles Kroger authentication, product search, and cart management.
"""

import re
from collections import Counter
from typing import Optional

from flask import (
    Blueprint,
    request,
    flash,
    redirect,
    url_for,
    g,
    session,
    current_app,
    render_template,
)
from flask_mail import Message
from werkzeug.wrappers import Response

from extensions import db, mail
from models import User
from services.aisle_service import save_picked_aisle
from utils import require_login
from logging_config import logger

kroger_bp = Blueprint("kroger", __name__)


def _modal_redirect(url: str) -> Response:
    """Redirect to a URL, converting any #modal-X hash to session["open_modal"]."""
    if "#" in url:
        base, modal_id = url.split("#", 1)
        session["open_modal"] = modal_id
        return redirect(base)
    return redirect(url)


def _get_household_kroger_user() -> User:
    """Return the Kroger-connected user for the current household."""
    kroger_user = g.user
    if g.household and g.household.kroger_user_id:
        kroger_user = User.query.get(g.household.kroger_user_id)
    return kroger_user


KROGER_FLOW_USER_KEY = "kroger_flow_user_id"


def _resolve_kroger_user(kroger_workflow) -> tuple[Optional[User], Optional[str]]:
    """
    Pick the Kroger account to use for this cart flow and return it with a valid token.

    Tries, in order: the account already chosen earlier in this flow, the
    household's designated Kroger account, then the logged-in member's own
    account. Each candidate's token is checked and refreshed if needed, so a
    member whose household account has expired can still shop with their own
    connected account instead of hitting a silent 401.
    """
    candidates: list[User] = []
    flow_user_id = session.get(KROGER_FLOW_USER_KEY)
    if flow_user_id:
        flow_user = db.session.get(User, flow_user_id)
        if flow_user:
            candidates.append(flow_user)
    for candidate in (_get_household_kroger_user(), g.user):
        if candidate and all(candidate.id != c.id for c in candidates):
            candidates.append(candidate)

    for candidate in candidates:
        if not candidate.oauth_token:
            continue
        token = kroger_workflow.ensure_valid_token(candidate)
        if token:
            session[KROGER_FLOW_USER_KEY] = candidate.id
            return candidate, token
        logger.warning(f"Kroger token unusable for user {candidate.id}; trying next account")

    session.pop(KROGER_FLOW_USER_KEY, None)
    return None, None


def _get_flow_kroger_user() -> Optional[User]:
    """Return the account chosen for the current flow, falling back to the household account."""
    flow_user_id = session.get(KROGER_FLOW_USER_KEY)
    if flow_user_id:
        flow_user = db.session.get(User, flow_user_id)
        if flow_user and flow_user.oauth_token:
            return flow_user
    return _get_household_kroger_user()


def _zip_error(message: str, zipcode: str = "") -> Response:
    """Reopen the ZIP code step with an explanation shown inside the modal."""
    session["kroger_zip_error"] = message
    session["kroger_zip"] = zipcode
    session["open_modal"] = "modal-zipcode"
    return redirect(url_for("main.homepage"))


def _requested_kroger_account() -> str:
    """Which Kroger account the sender chose: the household's ("household") or their own ("me")."""
    choice = request.args.get("kroger_account", "household")
    return choice if choice in ("household", "me") else "household"


def _send_target_user(choice: str) -> Optional[User]:
    """The account a cart will be sent to for the given choice."""
    return g.user if choice == "me" else _get_household_kroger_user()


def _account_label(user: Optional[User]) -> str:
    """Human-readable name for a Kroger account, from the viewer's point of view."""
    if not user:
        return "the household's Kroger account"
    if g.user and user.id == g.user.id:
        return "your Kroger account"
    return f"{user.username}'s Kroger account"


def _selected_store_address() -> Optional[str]:
    """Address of the store picked in this flow, if it's still in the session."""
    location_id = session.get("location_id")
    for store in session.get("stores") or []:
        address, city, store_id = store
        if store_id == location_id:
            return f"{address}, {city}"
    return None


def _kroger_send_accounts() -> dict:
    """Options for the 'Send to' choice on the confirm step."""
    household_user = _get_household_kroger_user()
    can_choose = bool(
        g.user
        and household_user
        and household_user.id != g.user.id
        and g.user.oauth_token
    )
    return {
        "household_label": _account_label(household_user),
        "household_owner": household_user.username if household_user else None,
        "household_is_self": bool(household_user and g.user and household_user.id == g.user.id),
        "can_choose": can_choose,
    }


@kroger_bp.app_context_processor
def _inject_kroger_send_accounts() -> dict:
    # Exposed as a function so the query only runs when a template asks for it
    return {"kroger_send_accounts": _kroger_send_accounts}


def _build_send_to_cart_resume_url(kroger_account: Optional[str] = None) -> str:
    """Build the send-to-cart URL that should be resumed after auth."""
    route_values = {}
    if request.args.get("confirmed"):
        route_values["confirmed"] = "true"
    if request.args.get("remove_added"):
        route_values["remove_added"] = "true"
    recipient_ids = [
        recipient_id
        for recipient_id in request.args.getlist("email_recipient_ids")
        if recipient_id
    ]
    if recipient_ids:
        route_values["email_recipient_ids"] = recipient_ids
    if request.args.get("include_grocery_list"):
        route_values["include_grocery_list"] = "true"
    account = kroger_account or request.args.get("kroger_account")
    if account in ("household", "me"):
        route_values["kroger_account"] = account
    return url_for("kroger.kroger_send_to_cart", **route_values)


def _get_household_notification_recipients(selected_user_ids) -> list[User]:
    """Return the selected household members who should receive a Kroger order notification."""
    if not g.household:
        return []

    selected_id_set = {
        int(user_id) for user_id in selected_user_ids if str(user_id).strip().isdigit()
    }
    if not selected_id_set:
        return []

    recipients = []
    for member in g.household.members:
        user = member.user
        if (
            not user
            or not user.email
            or user.id not in selected_id_set
        ):
            continue
        recipients.append(user)

    return recipients


def _build_grocery_list_email_items() -> list[str]:
    """Return the current pantry list items as user-facing labels."""
    if not g.grocery_list:
        return []

    grocery_items = []
    for item in g.grocery_list.items:
        ingredient = item.recipe_ingredient
        if not ingredient:
            continue
        grocery_items.append(
            _build_ingredient_label(
                ingredient.ingredient_name,
                ingredient.quantity,
                ingredient.measurement,
            )
        )

    return grocery_items


def _send_household_kroger_order_created_emails(
    recipient_ids: list[int],
    removed_exported_items: bool,
    include_grocery_list: bool,
    grocery_list_items: list[str],
    skipped_items: list[str],
) -> int:
    """Notify selected household members that a Kroger pickup order was created."""
    recipients = _get_household_notification_recipients(recipient_ids)
    if not recipients:
        return 0

    base_url = request.url_root.rstrip("/")
    response_email = current_app.config.get(
        "MAIL_DEFAULT_SENDER", "support@autocart.com"
    )
    household_name = g.household.name if g.household else "your household"
    grocery_list_name = g.grocery_list.name if g.grocery_list else "Shared Pantry List"
    grocery_list_status = (
        "Exported pantry list items were removed after the send."
        if removed_exported_items
        else "The household pantry list was left unchanged after the send."
    )
    include_grocery_list_in_email = include_grocery_list and bool(grocery_list_items)
    subject = f"Kroger pickup order created for {household_name}"

    for recipient in recipients:
        html_body = render_template(
            "kroger_pickup_order_created_email.html",
            recipient_name=recipient.username,
            created_by_name=g.user.username,
            household_name=household_name,
            grocery_list_name=grocery_list_name,
            grocery_list_status=grocery_list_status,
            include_grocery_list=include_grocery_list,
            grocery_list_items=grocery_list_items,
            skipped_items=skipped_items,
            homepage_url=base_url,
            household_settings_url=f"{base_url}/household/settings",
        )
        text_body = (
            f"Hi {recipient.username},\n\n"
            f"{g.user.username} created a Kroger pickup order for the {household_name} household.\n"
            f"Pantry list: {grocery_list_name}\n"
            f"Status: {grocery_list_status}\n\n"
            f"Open Auto-Cart: {base_url}\n"
            f"Household settings: {base_url}/household/settings\n\n"
        )
        if include_grocery_list_in_email:
            text_body += "Pantry List Items:\n"
            text_body += "\n".join(f"• {item}" for item in grocery_list_items)
            text_body += "\n\n"
        elif include_grocery_list:
            text_body += "Pantry List Items:\nThe pantry list is currently empty.\n\n"

        if skipped_items:
            text_body += "Skipped Items:\n"
            text_body += "\n".join(f"• {item}" for item in skipped_items)
            text_body += "\n\n"

        text_body += (
            "---\n"
            "Auto-Cart - Smart Household Grocery Management\n"
            f"For support: {response_email}"
        )
        msg = Message(
            subject=subject,
            sender=("Auto-Cart", response_email),
            recipients=[recipient.email],
            reply_to=response_email,
            body=text_body,
            html=html_body,
        )
        mail.send(msg)

    logger.info(
        "Sent Kroger pickup order notification email to %s recipients", len(recipients)
    )
    return len(recipients)


def _normalize_ingredient_value(value) -> str:
    """Normalize ingredient fields for display and matching."""
    if value in (None, ""):
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def _build_ingredient_label(name: str, quantity=None, measurement=None) -> str:
    """Build a user-facing ingredient label."""
    parts = [
        _normalize_ingredient_value(quantity),
        _normalize_ingredient_value(measurement),
        _normalize_ingredient_value(name),
    ]
    return " ".join(part for part in parts if part)


def _remove_exported_items_from_grocery_list(
    skipped_item_ids: list[int], skipped_ingredients: list[str]
) -> None:
    """Remove exported items from the pantry list, keeping skipped items when possible."""
    if not g.grocery_list:
        return

    kept_item_ids = {
        int(item_id) for item_id in skipped_item_ids if item_id is not None
    }
    remaining_skipped_labels = Counter(
        ingredient.strip()
        for ingredient in skipped_ingredients
        if ingredient and ingredient.strip()
    )

    removed_any = False
    for item in list(g.grocery_list.items):
        ingredient = item.recipe_ingredient
        item_label = _build_ingredient_label(
            ingredient.ingredient_name,
            ingredient.quantity,
            ingredient.measurement,
        )

        if item.id in kept_item_ids:
            if remaining_skipped_labels[item_label] > 0:
                remaining_skipped_labels[item_label] -= 1
            continue

        if remaining_skipped_labels[item_label] > 0:
            remaining_skipped_labels[item_label] -= 1
            continue

        db.session.delete(item)
        removed_any = True

    if removed_any:
        g.grocery_list.last_modified_by_user_id = g.user.id
        session.pop("selected_recipe_ids", None)
        db.session.commit()


def _store_kroger_recovery_prompt(
    title: str,
    message: str,
    primary_label: str,
    primary_url: str,
    secondary_label: str = None,
    secondary_url: str = None,
) -> None:
    """Store a persistent homepage recovery prompt for Kroger actions."""
    prompt = {
        "title": title,
        "message": message,
        "primary_label": primary_label,
        "primary_url": primary_url,
    }
    if secondary_label and secondary_url:
        prompt["secondary_label"] = secondary_label
        prompt["secondary_url"] = secondary_url
    session["kroger_recovery_prompt"] = prompt


def _queue_send_to_cart_reconnect_prompt(message: str) -> None:
    """Queue a reconnect prompt while preserving current cart selections."""
    session["kroger_post_auth_redirect"] = _build_send_to_cart_resume_url()
    _store_kroger_recovery_prompt(
        "Reconnect Kroger to finish sending your cart",
        message,
        "Reconnect Kroger",
        url_for("kroger.kroger_authenticate", resume="send-to-cart"),
        "Household Settings",
        url_for("main.household_settings"),
    )


def _clear_kroger_flow_session(kroger_session_manager=None) -> None:
    """Clear in-progress Kroger flow state and any recovery prompt."""
    kroger_session_manager = kroger_session_manager or current_app.config.get(
        "kroger_session_manager"
    )

    if kroger_session_manager:
        kroger_session_manager.clear_kroger_session_data()
    else:
        for key in [
            "products_for_cart",
            "items_to_choose_from",
            "location_id",
            "stores",
            "ingredient_details",
            "current_ingredient_detail",
            "skipped_ingredients",
            "skipped_grocery_list_item_ids",
        ]:
            session.pop(key, None)
        session["show_modal"] = False

    session.pop("kroger_recovery_prompt", None)
    session.pop("kroger_post_auth_redirect", None)


@kroger_bp.route("/dismiss-recovery-prompt", methods=["POST"])
@require_login
def dismiss_recovery_prompt() -> Response:
    """Dismiss the homepage recovery prompt and exit the current Kroger flow."""
    _clear_kroger_flow_session()
    return redirect(url_for("main.homepage"))


@kroger_bp.route("/authenticate")
@require_login
def kroger_authenticate() -> Response:
    """
    Redirect user to Kroger API for authentication.

    Returns:
        Redirect to Kroger OAuth page or homepage on error
    """
    try:
        # Get Kroger services from app config
        kroger_session_manager = current_app.config.get("kroger_session_manager")
        kroger_workflow = current_app.config.get("kroger_workflow")

        if not kroger_session_manager or not kroger_workflow:
            flash("Kroger integration not configured", "danger")
            return redirect(url_for("main.homepage"))

        success_redirect_url = None
        if request.args.get("resume") == "send-to-cart":
            success_redirect_url = session.get(
                "kroger_post_auth_redirect",
                url_for("kroger.kroger_send_to_cart", confirmed="true"),
            )
        else:
            kroger_session_manager.clear_kroger_session_data()
            session.pop(KROGER_FLOW_USER_KEY, None)
            session.pop("kroger_last_send", None)

            # A member doesn't need to log into Kroger when the household's
            # designated account still works.
            household_user = _get_household_kroger_user()
            if (
                household_user
                and household_user.id != g.user.id
                and household_user.oauth_token
                and kroger_workflow.ensure_valid_token(household_user)
            ):
                session[KROGER_FLOW_USER_KEY] = household_user.id
                return _modal_redirect(url_for("main.homepage") + "#modal-zipcode")

        result = kroger_workflow.handle_authentication(
            g.user,
            current_app.config["OAUTH2_BASE_URL"],
            current_app.config["REDIRECT_URL"],
            success_redirect_url=success_redirect_url,
        )
        return _modal_redirect(result)
    except Exception as e:
        logger.error(f"Kroger authentication error: {e}", exc_info=True)
        flash("Authentication error. Please try again.", "danger")
        return redirect(url_for("main.homepage"))


@kroger_bp.route("/callback")
@require_login
def callback() -> Response:
    """
    Receive bearer token and profile ID from Kroger API.

    Returns:
        Redirect to homepage with modal
    """
    authorization_code = request.args.get("code")
    error = request.args.get("error")

    if error:
        flash(f"Kroger authorization failed: {error}", "danger")
        return redirect(url_for("main.homepage"))

    if not authorization_code:
        flash("No authorization code received from Kroger", "danger")
        return redirect(url_for("main.homepage"))

    kroger_workflow = current_app.config.get("kroger_workflow")
    if not kroger_workflow:
        flash("Kroger integration not configured", "danger")
        return redirect(url_for("main.homepage"))

    success = kroger_workflow.handle_callback(
        authorization_code, g.user, current_app.config["REDIRECT_URL"]
    )

    if success:
        db.session.commit()
        post_auth_redirect = session.pop("kroger_post_auth_redirect", None)
        session.pop("kroger_recovery_prompt", None)
        if post_auth_redirect:
            flash(
                "Successfully reconnected to Kroger! Finishing your cart now.",
                "success",
            )
            return redirect(post_auth_redirect)
        flash("Successfully connected to Kroger!", "success")
    else:
        flash("Failed to connect to Kroger. Please try again.", "danger")

    if g.user and g.user.oauth_token:
        session[KROGER_FLOW_USER_KEY] = g.user.id
    session["open_modal"] = "modal-zipcode"
    return redirect(url_for("main.homepage"))


@kroger_bp.route("/location-search", methods=["POST"])
@require_login
def location_search() -> Response:
    """
    Send request to Kroger API for locations.

    Returns:
        Redirect to homepage with store selection modal
    """
    raw_zip = (request.form.get("zipcode") or "").strip()
    # Accept "40391", "40391-1234" or " 40391 " and search on the 5-digit ZIP
    zipcode = re.sub(r"\D", "", raw_zip)[:5]
    if len(zipcode) != 5:
        return _zip_error("Enter a 5-digit ZIP code.", raw_zip)

    kroger_workflow = current_app.config.get("kroger_workflow")
    if not kroger_workflow:
        flash("Kroger integration not configured", "danger")
        return redirect(url_for("main.homepage"))

    kroger_user, token = _resolve_kroger_user(kroger_workflow)
    if not kroger_user:
        session["kroger_zip"] = zipcode
        _store_kroger_recovery_prompt(
            "Reconnect Kroger to pick a store",
            "The Kroger connection for your household has expired. "
            "Reconnect to search for stores and build your cart.",
            "Reconnect Kroger",
            url_for("kroger.kroger_authenticate"),
            "Household Settings",
            url_for("main.household_settings"),
        )
        return redirect(url_for("main.homepage"))

    stores = kroger_workflow.kroger_service.get_stores(zipcode, token)
    if stores is None:
        return _zip_error(
            "We couldn't reach Kroger just now. Please try again in a moment.", zipcode
        )
    if not stores:
        return _zip_error(
            f"No Kroger stores found near {zipcode}. Try a nearby ZIP code.", zipcode
        )

    kroger_workflow.session_manager.store_stores(stores)
    session.pop("kroger_zip_error", None)
    session["kroger_zip"] = zipcode
    return _modal_redirect(url_for("main.homepage") + "#modal-store")


@kroger_bp.route("/select-store", methods=["POST"])
@require_login
def select_store() -> Response:
    """
    Store user selected store ID in session.

    Returns:
        Redirect to homepage
    """
    store_id = request.form.get("store_id")

    kroger_workflow = current_app.config.get("kroger_workflow")
    if not kroger_workflow:
        flash("Kroger integration not configured", "danger")
        return redirect(url_for("main.homepage"))

    redirect_url = kroger_workflow.handle_store_selection(store_id)

    # Remember the store so shopping mode can show its aisles
    store_address = _selected_store_address()
    if g.household and store_address:
        g.household.kroger_location_id = store_id
        g.household.kroger_store_address = store_address
        db.session.commit()

    return redirect(redirect_url)


@kroger_bp.route("/product-search", methods=["GET", "POST"])
@require_login
def kroger_product_search() -> Response:
    """
    Search Kroger for ingredients based on name and present user with options.

    Returns:
        Redirect to homepage with product selection modal
    """
    # Use the account validated earlier in this flow
    kroger_user = _get_flow_kroger_user()

    if not kroger_user or not kroger_user.oauth_token:
        flash("Please connect a Kroger account first", "danger")
        return redirect(url_for("main.homepage"))

    kroger_service = current_app.config.get("kroger_service")
    kroger_session_manager = current_app.config.get("kroger_session_manager")
    kroger_workflow = current_app.config.get("kroger_workflow")

    if not all([kroger_service, kroger_session_manager, kroger_workflow]):
        flash("Kroger integration not configured", "danger")
        return redirect(url_for("main.homepage"))

    # Handle custom search if provided
    if request.method == "POST":
        custom_search = request.form.get("custom_search", "").strip()
        if custom_search:
            # Perform custom search
            from kroger import parse_kroger_products

            response = kroger_service.search_products(
                custom_search, session.get("location_id"), kroger_user.oauth_token
            )
            if response:
                products = parse_kroger_products(response)
                # Get current ingredient detail or create a generic one
                current_ingredient = session.get(
                    "current_ingredient_detail",
                    {"name": custom_search, "quantity": "1", "measurement": "unit"},
                )
                kroger_session_manager.store_product_choices(
                    products, current_ingredient
                )
            return _modal_redirect(url_for("main.homepage") + "#modal-ingredient")

    # Default behavior - search for next ingredient
    redirect_url = kroger_workflow.handle_product_search(kroger_user.oauth_token)
    return _modal_redirect(redirect_url)


@kroger_bp.route("/item-choice", methods=["POST"])
@require_login
def item_choice() -> Response:
    """
    Store user selected product ID(s) and quantities in session.

    Returns:
        Redirect to product search or send to cart
    """
    # Support both single and multiple selections
    product_ids = request.form.getlist("product_id")
    quantities = request.form.getlist("quantity")

    if not product_ids:
        flash("Please select at least one product", "warning")
        return redirect(url_for("kroger.kroger_product_search"))

    kroger_session_manager = current_app.config.get("kroger_session_manager")
    if not kroger_session_manager:
        flash("Kroger integration not configured", "danger")
        return redirect(url_for("main.homepage"))

    # Ensure we have quantities for all products
    if len(quantities) < len(product_ids):
        quantities.extend(["1"] * (len(product_ids) - len(quantities)))

    # Convert quantities to integers
    quantities = [int(q) if q.isdigit() and int(q) > 0 else 1 for q in quantities]

    # Adding to the cart clears the choices, so save the aisle first
    current_ingredient = session.get("current_ingredient_detail") or {}
    save_picked_aisle(
        g.household,
        session.get("location_id"),
        current_ingredient.get("name"),
        [p for p in session.get("items_to_choose_from", []) if p["id"] in product_ids],
    )

    # Add products to cart
    if len(product_ids) == 1:
        kroger_session_manager.add_product_to_cart(product_ids[0], quantities[0])
    else:
        kroger_session_manager.add_multiple_products_to_cart(product_ids, quantities)

    # Check if there are more ingredients
    if kroger_session_manager.has_more_ingredients():
        return redirect(url_for("kroger.kroger_product_search"))
    else:
        return _modal_redirect(url_for("main.homepage") + "#modal-coupons")


@kroger_bp.route("/send-to-cart", methods=["POST", "GET"])
@require_login
def kroger_send_to_cart() -> Response:
    """
    Add selected products to user's Kroger cart.

    Returns:
        Redirect to homepage or skipped ingredients modal
    """
    kroger_session_manager = current_app.config.get("kroger_session_manager")
    kroger_workflow = current_app.config.get("kroger_workflow")

    if not kroger_session_manager or not kroger_workflow:
        flash("Kroger integration not configured", "danger")
        return redirect(url_for("main.homepage"))

    should_remove_added = request.args.get("remove_added") == "true"
    selected_recipient_ids = [
        int(recipient_id)
        for recipient_id in request.args.getlist("email_recipient_ids")
        if recipient_id.isdigit()
    ]
    include_grocery_list = request.args.get("include_grocery_list") == "true"
    account_choice = _requested_kroger_account()

    # Check if there are skipped ingredients
    skipped = kroger_session_manager.get_skipped_ingredients()
    cart_products = kroger_session_manager.get_cart_products()

    # Nothing to send: either these picks already went to Kroger (e.g. the
    # user came back with the browser's Back button), or nothing was picked.
    # Never call Kroger with an empty cart; it fails, and so would every retry.
    if not cart_products:
        session.pop("kroger_recovery_prompt", None)
        session.pop("kroger_post_auth_redirect", None)
        last_send = session.get("kroger_last_send")
        if last_send:
            last_send["repeat"] = True
            session["kroger_last_send"] = last_send
            session["open_modal"] = "modal-kroger-sent"
            return redirect(url_for("main.homepage"))
        _clear_kroger_flow_session(kroger_session_manager)
        flash(
            "No products were picked, so there was nothing to send to Kroger. "
            "Start again and choose a product for at least one item.",
            "warning",
        )
        return redirect(url_for("main.homepage"))

    # Always show the export summary before the final send.
    if not request.args.get("confirmed"):
        return _modal_redirect(url_for("main.homepage") + "#modal-skipped")

    kroger_user = _send_target_user(account_choice)
    sending_for_someone_else = bool(kroger_user and kroger_user.id != g.user.id)
    valid_token = (
        kroger_workflow.ensure_valid_token(kroger_user)
        if kroger_user and kroger_user.oauth_token
        else None
    )

    if not valid_token:
        if sending_for_someone_else:
            # The member can't reconnect someone else's Kroger account; offer
            # their own account instead (they'll be asked to connect if needed).
            owner = kroger_user.username
            session["kroger_post_auth_redirect"] = _build_send_to_cart_resume_url(
                kroger_account="me"
            )
            _store_kroger_recovery_prompt(
                f"{owner}'s Kroger connection has expired",
                f"Ask {owner} to reconnect Kroger in Household Settings, or send this "
                "cart to your own Kroger account. Your picks are saved.",
                "Send to my Kroger account",
                url_for("kroger.kroger_authenticate", resume="send-to-cart"),
                "Household Settings",
                url_for("main.household_settings"),
            )
        else:
            _queue_send_to_cart_reconnect_prompt(
                "Your Kroger connection expired before we could send your cart. "
                "Reconnect to continue, and we’ll keep your current selections ready."
            )
        return redirect(url_for("main.homepage"))

    # Capture what the confirmation needs before the flow state is cleared
    sent_count = sum(
        int(p.get("quantity", 1)) if isinstance(p, dict) else 1 for p in cart_products
    )
    store_address = _selected_store_address()

    success = kroger_workflow.handle_send_to_cart(valid_token)
    if success:
        grocery_list_items = _build_grocery_list_email_items()
        if should_remove_added:
            _remove_exported_items_from_grocery_list(
                kroger_session_manager.get_skipped_grocery_list_item_ids(), skipped
            )
        if selected_recipient_ids:
            try:
                sent_count = _send_household_kroger_order_created_emails(
                    recipient_ids=selected_recipient_ids,
                    removed_exported_items=should_remove_added,
                    include_grocery_list=include_grocery_list,
                    grocery_list_items=grocery_list_items,
                    skipped_items=skipped,
                )
                if sent_count:
                    flash(
                        f"Sent the Kroger order update to {sent_count} "
                        f"household member{'s' if sent_count != 1 else ''}.",
                        "success",
                    )
                else:
                    flash(
                        "No order update email was sent — the selected recipients "
                        "couldn't be found.",
                        "warning",
                    )
            except Exception as e:
                logger.error(
                    f"Failed to send Kroger household notification emails: {e}",
                    exc_info=True,
                )
                flash(
                    "Your cart was sent to Kroger, but the order update email "
                    "couldn't be sent. Check the mail server configuration.",
                    "danger",
                )
        _clear_kroger_flow_session(kroger_session_manager)
        session["kroger_last_send"] = {
            "count": sent_count,
            "account_label": _account_label(kroger_user),
            "account_owner": kroger_user.username,
            "is_self": not sending_for_someone_else,
            "store": store_address,
            "repeat": False,
        }
        session["open_modal"] = "modal-kroger-sent"
        return redirect(url_for("main.homepage"))

    session.pop("kroger_post_auth_redirect", None)
    _store_kroger_recovery_prompt(
        "We couldn't send your cart to Kroger",
        "Kroger's servers had trouble adding your items. Your picks are saved, "
        "so you can try again in a moment without starting over.",
        "Try Again",
        _build_send_to_cart_resume_url(),
    )
    return redirect(url_for("main.homepage"))


@kroger_bp.route("/skip-ingredient", methods=["POST"])
@require_login
def skip_ingredient() -> Response:
    """
    Skip current ingredient and move to next one.

    Returns:
        Redirect to product search or send to cart
    """
    kroger_session_manager = current_app.config.get("kroger_session_manager")
    if not kroger_session_manager:
        flash("Kroger integration not configured", "danger")
        return redirect(url_for("main.homepage"))

    # Track the skipped ingredient
    current_ingredient = session.get("current_ingredient_detail", {})
    if current_ingredient:
        ingredient_name = _build_ingredient_label(
            current_ingredient.get("name", "Unknown"),
            current_ingredient.get("quantity", ""),
            current_ingredient.get("measurement", ""),
        )
        kroger_session_manager.track_skipped_ingredient(
            ingredient_name, current_ingredient.get("grocery_list_item_id")
        )

    if kroger_session_manager.has_more_ingredients():
        return redirect(url_for("kroger.kroger_product_search"))
    else:
        return _modal_redirect(url_for("main.homepage") + "#modal-coupons")
