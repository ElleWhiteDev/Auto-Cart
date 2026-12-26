"""
Main routes blueprint.

Handles homepage, household management, and general application routes.
"""

from typing import Optional, Union, Dict, Any, Tuple
from flask import (
    Blueprint,
    render_template,
    request,
    flash,
    redirect,
    url_for,
    g,
    session,
    jsonify,
    current_app,
    make_response,
)
from werkzeug.wrappers import Response
from flask_mail import Message

from extensions import db, mail
from models import User, Recipe, GroceryList, HomesteadConnection, Household, HouseholdMember, PantryStaple, RecipeTag, WidgetConnection
from forms import AddRecipeForm
from routes.homestead import new_connection_code
from utils import require_login, initialize_session_defaults, render_email
from logging_config import logger

main_bp = Blueprint("main", __name__)


@main_bp.route("/privacy")
def privacy() -> str:
    """Public privacy policy (linked from the footer and the Alexa skill listing)."""
    contact_email = current_app.config.get("MAIL_DEFAULT_SENDER") or "autocartgrocerylist@gmail.com"
    return render_template("privacy.html", contact_email=contact_email)


@main_bp.route("/")
def homepage() -> Union[str, Response]:
    """
    Show homepage with recipes and pantry list.

    Requires login and household membership.

    Returns:
        Rendered homepage template or redirect
    """
    # Redirect to login if not authenticated
    if not g.user:
        return redirect(url_for("auth.login"))

    # If user has no household, redirect to household creation
    if not g.household:
        return redirect(url_for("main.create_household"))

    initialize_session_defaults()

    # Get household recipes (both personal and shared)
    recipes = Recipe.query.filter(
        (Recipe.household_id == g.household.id)
        | ((Recipe.user_id == g.user.id) & (Recipe.household_id.is_(None)))
    ).order_by(Recipe.name.asc()).all()

    selected_recipe_ids = session.get("selected_recipe_ids", [])
    logger.debug(f"Selected recipe IDs: {selected_recipe_ids}")
    logger.debug(f"User recipe IDs: {[recipe.id for recipe in recipes]}")

    # Get household members for email selection
    household_members = HouseholdMember.query.filter_by(
        household_id=g.household.id
    ).all()
    household_users = [m.user for m in household_members]
    kroger_email_recipients = [
        member.user
        for member in household_members
        if member.user and member.user.email
    ]

    # Get all household pantry lists
    all_grocery_lists = (
        GroceryList.query.filter_by(household_id=g.household.id)
        .order_by(GroceryList.last_modified_at.desc())
        .all()
    )

    staples = PantryStaple.query.filter_by(household_id=g.household.id).all()
    staple_names = {s.ingredient_name for s in staples}

    all_tags = (
        RecipeTag.query
        .filter_by(household_id=g.household.id)
        .order_by(RecipeTag.name)
        .all()
    )

    open_modal = session.pop("open_modal", None)

    kroger_session_manager = current_app.config.get("kroger_session_manager")
    cart_savings_items, cart_total_savings = (
        kroger_session_manager.get_cart_savings() if kroger_session_manager else ([], 0)
    )

    form = AddRecipeForm()
    return render_template(
        "index.html",
        form=form,
        recipes=recipes,
        selected_recipe_ids=selected_recipe_ids,
        all_users=household_users,
        kroger_email_recipients=kroger_email_recipients,
        kroger_email_recipient_count=len(kroger_email_recipients),
        all_grocery_lists=all_grocery_lists,
        open_modal=open_modal,
        staple_names=staple_names,
        all_tags=all_tags,
        cart_savings_items=cart_savings_items,
        cart_total_savings=cart_total_savings,
    )


@main_bp.route("/household/setup", methods=["GET", "POST"])
@require_login
def household_setup() -> Union[str, Response]:
    """
    Setup page for new users to create or join a household.

    Returns:
        Rendered household setup template or redirect to homepage
    """
    # If user already has a household, redirect to homepage
    if g.household:
        return redirect(url_for("main.homepage"))

    if request.method == "POST":
        action = request.form.get("action")

        if action == "create":
            household_name = request.form.get("household_name", "").strip()

            if not household_name:
                flash("Please enter a household name", "danger")
                return render_template("household_setup.html")

            # Create new household
            household = Household(name=household_name)
            db.session.add(household)
            db.session.flush()  # Get household ID

            # Add user as owner
            member = HouseholdMember(
                household_id=household.id, user_id=g.user.id, role="owner"
            )
            db.session.add(member)
            db.session.commit()

            flash(f'Household "{household_name}" created successfully!', "success")
            return redirect(url_for("main.homepage"))

        elif action == "join":
            owner_email = (
                request.form.get("owner_email", "").strip()
                or request.form.get("join_code", "").strip()
            )

            if not owner_email:
                flash("Please enter the household owner's email", "danger")
                return render_template("household_setup.html")

            owner = User.query.filter(
                db.func.lower(User.email) == owner_email.lower()
            ).first()
            if not owner:
                flash(
                    "No user found with that email. Please check it and try again.",
                    "danger",
                )
                return render_template("household_setup.html")

            membership = HouseholdMember.query.filter_by(
                user_id=owner.id, role="owner"
            ).first()

            if not membership:
                flash(
                    "That user doesn't own a household yet. Please ask them to create one first.",
                    "danger",
                )
                return render_template("household_setup.html")

            existing_membership = HouseholdMember.query.filter_by(
                household_id=membership.household_id, user_id=g.user.id
            ).first()

            if existing_membership:
                session["household_id"] = membership.household_id
                flash(
                    f"You are already a member of {membership.household.name}",
                    "warning",
                )
                return redirect(url_for("main.homepage"))

            new_membership = HouseholdMember(
                household_id=membership.household_id,
                user_id=g.user.id,
                role="member",
            )
            db.session.add(new_membership)
            db.session.commit()

            session["household_id"] = membership.household_id
            flash(f"Successfully joined {membership.household.name}!", "success")
            return redirect(url_for("main.homepage"))

    return render_template("household_setup.html")


@main_bp.route("/household/create", methods=["GET", "POST"])
@require_login
def create_household() -> Union[str, Response]:
    """
    Create a new household.

    Returns:
        Rendered create household template or redirect to homepage
    """
    if request.method == "POST":
        household_name = request.form.get("household_name", "").strip()

        if not household_name:
            flash("Please enter a household name", "danger")
            return render_template("create_household.html")

        # Create new household
        household = Household(name=household_name)
        db.session.add(household)
        db.session.flush()

        # Add user as owner
        member = HouseholdMember(
            household_id=household.id, user_id=g.user.id, role="owner"
        )
        db.session.add(member)
        db.session.commit()

        flash(f'Household "{household_name}" created successfully!', "success")
        return redirect(url_for("main.homepage"))

    return render_template("create_household.html")


@main_bp.route("/household/settings")
@require_login
def household_settings() -> Union[str, Response]:
    """
    View and manage household settings.

    Returns:
        Rendered household settings template or redirect
    """
    if not g.household:
        return redirect(url_for("main.create_household"))

    members = HouseholdMember.query.filter_by(household_id=g.household.id).all()

    # Get Kroger account user if set
    kroger_user = None
    if g.household.kroger_user_id:
        kroger_user = User.query.get(g.household.kroger_user_id)

    # Get all households the user belongs to for switching
    user_households = g.user.get_households()

    return render_template(
        "household_settings.html",
        household=g.household,
        members=members,
        kroger_user=kroger_user,
        is_owner=(g.household_member.role == "owner"),
        homestead=db.session.get(HomesteadConnection, g.household.id),
        widget=db.session.get(WidgetConnection, (g.household.id, g.user.id)),
        user_households=user_households,
    )


@main_bp.route("/household/homestead/connect", methods=["POST"])
@require_login
def connect_homestead() -> Any:
    """Make a connection code for Homestead and show it once."""
    if not g.household or g.household_member.role != "owner":
        flash("Only household owners can connect Homestead", "danger")
        return redirect(url_for("main.household_settings"))
    code = new_connection_code(g.household.id, g.user.id)
    # Straight to the page, not through flash, which would keep it in a cookie
    response = make_response(render_template("homestead_code.html", code=code))
    response.headers["Cache-Control"] = "no-store"
    return response


@main_bp.route("/household/homestead/disconnect", methods=["POST"])
@require_login
def disconnect_homestead() -> Response:
    """Stop Homestead's code from working."""
    if not g.household or g.household_member.role != "owner":
        flash("Only household owners can disconnect Homestead", "danger")
        return redirect(url_for("main.household_settings"))
    HomesteadConnection.query.filter_by(household_id=g.household.id).delete()
    db.session.commit()
    flash("Homestead disconnected", "success")
    return redirect(url_for("main.household_settings"))


@main_bp.route("/household/invite", methods=["POST"])
@require_login
def invite_household_member() -> Response:
    """
    Invite a user to the household by username.

    Returns:
        Redirect to household settings
    """
    if not g.household or g.household_member.role != "owner":
        flash("Only household owners can invite members", "danger")
        return redirect(url_for("main.household_settings"))

    username = request.form.get("username", "").strip()

    if not username:
        flash("Please enter a username", "danger")
        return redirect(url_for("main.household_settings"))

    # Find user
    user = User.query.filter_by(username=username).first()
    if not user:
        flash(f'User "{username}" not found', "danger")
        return redirect(url_for("main.household_settings"))

    # Check if already a member
    existing = HouseholdMember.query.filter_by(
        household_id=g.household.id, user_id=user.id
    ).first()
    if existing:
        flash(f"{username} is already a member of this household", "warning")
        return redirect(url_for("main.household_settings"))

    # Add as member
    member = HouseholdMember(
        household_id=g.household.id, user_id=user.id, role="member"
    )
    db.session.add(member)
    db.session.commit()

    flash(f"{username} has been added to the household!", "success")
    return redirect(url_for("main.household_settings"))


@main_bp.route("/household/remove-member/<int:user_id>", methods=["POST"])
@require_login
def remove_household_member(user_id: int) -> Response:
    """
    Remove a member from the household.

    Args:
        user_id: User ID to remove

    Returns:
        Redirect to household settings
    """
    if not g.household or g.household_member.role != "owner":
        flash("Only household owners can remove members", "danger")
        return redirect(url_for("main.household_settings"))

    if user_id == g.user.id:
        flash("You cannot remove yourself from the household", "danger")
        return redirect(url_for("main.household_settings"))

    membership = HouseholdMember.query.filter_by(
        household_id=g.household.id, user_id=user_id
    ).first()

    if not membership:
        flash("Member not found", "danger")
        return redirect(url_for("main.household_settings"))

    db.session.delete(membership)
    db.session.commit()

    flash("Member removed successfully", "success")
    return redirect(url_for("main.household_settings"))


@main_bp.route("/household/set-kroger-user/<int:user_id>", methods=["POST"])
@require_login
def set_kroger_user(user_id: int) -> Response:
    """
    Set the household's Kroger account user.

    Args:
        user_id: User ID to set as Kroger account

    Returns:
        Redirect to household settings
    """
    if not g.household or g.household_member.role != "owner":
        flash("Only household owners can set the Kroger account", "danger")
        return redirect(url_for("main.household_settings"))

    # Verify user is a member and has Kroger connected
    membership = HouseholdMember.query.filter_by(
        household_id=g.household.id, user_id=user_id
    ).first()

    if not membership:
        flash("User is not a member of this household", "danger")
        return redirect(url_for("main.household_settings"))

    user = User.query.get(user_id)
    if not user.oauth_token:
        flash("This user has not connected their Kroger account yet", "warning")
        return redirect(url_for("main.household_settings"))

    g.household.kroger_user_id = user_id
    db.session.commit()

    flash(f"Kroger account set to {user.username}", "success")
    return redirect(url_for("main.household_settings"))


@main_bp.route("/household/switch/<int:household_id>")
@require_login
def switch_household(household_id: int) -> Response:
    """
    Switch to a different household.

    Args:
        household_id: Household ID to switch to

    Returns:
        Redirect to homepage
    """
    # Verify user is a member
    membership = HouseholdMember.query.filter_by(
        household_id=household_id, user_id=g.user.id
    ).first()

    if not membership:
        flash("You are not a member of that household", "danger")
        return redirect(url_for("main.homepage"))

    session["household_id"] = household_id
    flash("Switched household successfully", "success")
    return redirect(url_for("main.homepage"))


@main_bp.route("/household/edit-name", methods=["POST"])
@require_login
def edit_household_name() -> Response:
    """
    Edit household name.

    Returns:
        Redirect to household settings
    """
    if not g.household or g.household_member.role != "owner":
        flash("Only household owners can edit the household name", "danger")
        return redirect(url_for("main.household_settings"))

    household_name = request.form.get("household_name", "").strip()

    if not household_name:
        flash("Please enter a household name", "danger")
        return redirect(url_for("main.household_settings"))

    g.household.name = household_name
    db.session.commit()

    flash("Household name updated successfully", "success")
    return redirect(url_for("main.household_settings"))


@main_bp.route("/household/delete", methods=["POST"])
@require_login
def delete_household() -> Response:
    """
    Delete household and all associated data.

    Returns:
        Redirect to household setup
    """
    if not g.household or g.household_member.role != "owner":
        flash("Only household owners can delete the household", "danger")
        return redirect(url_for("main.household_settings"))

    household_id = g.household.id
    household_name = g.household.name

    # Delete household (cascade will handle related records)
    db.session.delete(g.household)
    db.session.commit()

    # Clear session
    session.pop("household_id", None)

    flash(f'Household "{household_name}" has been deleted', "success")
    return redirect(url_for("main.household_setup"))


@main_bp.route("/household/toggle-meal-plan-emails", methods=["POST"])
@require_login
def toggle_meal_plan_emails() -> Tuple[Dict[str, Any], int]:
    """
    Toggle meal plan email notifications for a household member.

    Returns:
        JSON response with success status or error message
    """
    try:
        data = request.get_json()
        member_id = data.get("member_id")
        enabled = data.get("enabled")

        if member_id is None or enabled is None:
            return jsonify({"success": False, "error": "Missing required fields"}), 400

        # Get the household member record
        member = HouseholdMember.query.get(member_id)

        if not member:
            return jsonify({"success": False, "error": "Member not found"}), 404

        # Verify the current user is updating their own preference
        if member.user_id != g.user.id:
            return jsonify(
                {
                    "success": False,
                    "error": "You can only update your own email preferences",
                }
            ), 403

        # Update preference
        member.receive_meal_plan_emails = enabled
        db.session.commit()

        logger.info(
            f"User {g.user.username} {'enabled' if enabled else 'disabled'} meal plan emails"
        )

        return jsonify({"success": True}), 200

    except Exception as e:
        db.session.rollback()
        logger.error(f"Error toggling meal plan email preference: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@main_bp.route("/household/toggle-chef-assignment-emails", methods=["POST"])
@require_login
def toggle_chef_assignment_emails() -> Tuple[Dict[str, Any], int]:
    """
    Toggle chef assignment email notifications for a household member.

    Returns:
        JSON response with success status or error message
    """
    try:
        data = request.get_json()
        member_id = data.get("member_id")
        enabled = data.get("enabled")

        if member_id is None or enabled is None:
            return jsonify({"success": False, "error": "Missing required fields"}), 400

        # Get the household member record
        member = HouseholdMember.query.get(member_id)

        if not member:
            return jsonify({"success": False, "error": "Member not found"}), 404

        # Verify the current user is updating their own preference
        if member.user_id != g.user.id:
            return jsonify(
                {
                    "success": False,
                    "error": "You can only update your own email preferences",
                }
            ), 403

        # Update preference
        member.receive_chef_assignment_emails = enabled
        db.session.commit()

        logger.info(
            f"User {g.user.username} {'enabled' if enabled else 'disabled'} chef assignment emails"
        )

        return jsonify({"success": True}), 200

    except Exception as e:
        db.session.rollback()
        logger.error(
            f"Error toggling chef assignment email preference: {e}", exc_info=True
        )
        return jsonify({"success": False, "error": str(e)}), 500


@main_bp.route("/household/toggle-weekly-reminder-emails", methods=["POST"])
@require_login
def toggle_weekly_reminder_emails() -> Tuple[Dict[str, Any], int]:
    """
    Toggle the Sunday evening meal plan reminder email for a household member.

    Returns:
        JSON response with success status or error message
    """
    try:
        data = request.get_json()
        member_id = data.get("member_id")
        enabled = data.get("enabled")

        if member_id is None or enabled is None:
            return jsonify({"success": False, "error": "Missing required fields"}), 400

        # Get the household member record
        member = HouseholdMember.query.get(member_id)

        if not member:
            return jsonify({"success": False, "error": "Member not found"}), 404

        # Verify the current user is updating their own preference
        if member.user_id != g.user.id:
            return jsonify(
                {
                    "success": False,
                    "error": "You can only update your own email preferences",
                }
            ), 403

        # Update preference
        member.receive_weekly_reminder_emails = enabled
        db.session.commit()

        logger.info(
            f"User {g.user.username} {'enabled' if enabled else 'disabled'} weekly reminder emails"
        )

        return jsonify({"success": True}), 200

    except Exception as e:
        db.session.rollback()
        logger.error(
            f"Error toggling weekly reminder email preference: {e}", exc_info=True
        )
        return jsonify({"success": False, "error": str(e)}), 500


@main_bp.route("/submit-feedback", methods=["POST"])
@require_login
def submit_feedback() -> Response:
    """
    Handle user feedback submission.

    Returns:
        Redirect to previous page with success/error message
    """
    feedback_type = request.form.get("feedback_type", "").strip()
    message = request.form.get("message", "").strip()

    if not feedback_type or not message:
        flash("Please fill in all fields", "danger")
        return redirect(request.referrer or url_for("main.homepage"))

    try:
        # Send feedback email to admin/support
        admin_email = "ellewhitedev@gmail.com"  # You can move this to config

        msg = Message(
            subject=f"Auto Cart Feedback: {feedback_type.title()}",
            sender="noreply@autocart.com",
            recipients=[admin_email],
        )

        msg.body = f"""
New feedback received from Auto Cart:

User: {g.user.username} ({g.user.email})
Feedback Type: {feedback_type.title()}
Household: {g.household.name if g.household else "None"}

Message:
{message}

---
Submitted at: {__import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
"""

        msg.html = render_email(
            "emails/feedback.html",
            username=g.user.username,
            user_email=g.user.email,
            feedback_type=feedback_type.title(),
            household_name=g.household.name if g.household else "None",
            message=message,
            submitted_at=__import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )

        mail.send(msg)
        flash("Thank you for your feedback! We'll review it shortly.", "success")
        logger.info(f"Feedback submitted by user {g.user.id}: {feedback_type}")

    except Exception as e:
        logger.error(f"Error sending feedback email: {e}", exc_info=True)
        flash(
            "There was an error submitting your feedback. Please try again later.",
            "danger",
        )

    return redirect(request.referrer or url_for("main.homepage"))
