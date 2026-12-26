"""
Recipe management routes blueprint.

Handles recipe CRUD operations, ingredient management, and recipe extraction.
"""

from flask import (
    Blueprint,
    render_template,
    request,
    flash,
    redirect,
    url_for,
    g,
    jsonify,
    session,
)
from werkzeug.wrappers import Response

from extensions import db, limiter
from models import Recipe, RecipeIngredient, GroceryList, GroceryListItem, RecipeTag, PantryStaple
from forms import AddRecipeForm
from utils import (
    require_login,
    CURR_GROCERY_LIST_KEY,
    parse_quantity_string,
    format_quantity,
    get_est_now,
    parse_simple_ingredient,
)
from logging_config import logger
from recipe_scraper import scrape_recipe_data
from typing import Optional, Union

recipes_bp = Blueprint("recipes", __name__)


@recipes_bp.route("/add-recipe", methods=["POST"])
@require_login
def add_recipe() -> Response:
    """
    Add a new recipe.

    Returns:
        Redirect to homepage
    """
    form = AddRecipeForm()

    if form.validate_on_submit():
        name = form.name.data
        ingredients_text = form.ingredients_text.data
        url = form.url.data
        notes = form.notes.data
        user_id = g.user.id

        # All recipes are household recipes
        visibility = "household"

        try:
            recipe = Recipe.create_recipe(
                ingredients_text,
                url,
                user_id,
                name,
                notes,
                household_id=g.household.id if g.household else None,
                visibility=visibility,
            )
            db.session.add(recipe)
            db.session.commit()
            flash("Recipe created successfully!", "success")
            return redirect(url_for("main.homepage"))
        except Exception as error:
            db.session.rollback()
            logger.error(f"Recipe creation error: {error}", exc_info=True)
            flash("Error Occurred. Please try again", "danger")
            return redirect(url_for("main.homepage"))
    else:
        logger.warning(f"Form validation failed: {form.errors}")
        flash("Form validation failed. Please check your input.", "danger")

    return redirect(url_for("main.homepage"))


@recipes_bp.route("/recipe/<int:recipe_id>", methods=["GET", "POST"])
def view_recipe(recipe_id: int) -> Union[str, Response]:
    """
    View or edit a recipe.

    Args:
        recipe_id: Recipe ID

    Returns:
        Rendered recipe template or redirect to homepage
    """
    recipe = Recipe.query.get_or_404(recipe_id)

    ingredients_text = "\n".join(
        f"{format_quantity(ingr.quantity)} {ingr.measurement} {ingr.ingredient_name}"
        for ingr in recipe.recipe_ingredients
    )

    form = AddRecipeForm(obj=recipe, ingredients_text=ingredients_text)

    if form.validate_on_submit():
        recipe.name = form.name.data
        recipe.url = form.url.data
        recipe.notes = form.notes.data

        # Replace ingredients; delete-orphan cascade removes the old rows
        recipe.recipe_ingredients = Recipe.build_ingredients(form.ingredients_text.data)

        try:
            db.session.commit()
            flash("Recipe updated successfully!", "success")
            return redirect(url_for("auth.profile"))
        except Exception as error:
            db.session.rollback()
            logger.error(f"Recipe update error: {error}", exc_info=True)
            flash("Error occurred. Please try again", "danger")

    other_households = []
    if g.user:
        other_households = [
            h for h in g.user.get_households()
            if h.id != (g.household.id if g.household else None)
        ]

    household_tags = []
    if g.household:
        from models import RecipeTag
        household_tags = RecipeTag.query.filter_by(
            household_id=g.household.id
        ).order_by(RecipeTag.name).all()

    current_tag_names = ",".join(t.name for t in recipe.tags)

    return render_template(
        "recipe.html",
        recipe=recipe,
        form=form,
        other_households=other_households,
        household_tags=household_tags,
        current_tag_names=current_tag_names,
    )


@recipes_bp.route("/recipe/<int:recipe_id>/delete", methods=["POST"])
@require_login
def delete_recipe(recipe_id: int) -> Response:
    """
    Delete a recipe.

    Args:
        recipe_id: Recipe ID

    Returns:
        Redirect to profile page
    """
    recipe = Recipe.query.get_or_404(recipe_id)

    if recipe.user_id != g.user.id:
        flash("Unauthorized", "danger")
        return redirect(url_for("auth.profile"))

    db.session.delete(recipe)
    db.session.commit()
    flash("Recipe deleted successfully!", "success")
    return redirect(url_for("auth.profile"))


def _scrape_and_clean(url: str) -> tuple[Optional[dict], Optional[str]]:
    """Scrape a recipe URL and clean its ingredients.

    Returns (data, None) with form-ready "name", "ingredients_text", "notes"
    and "url" keys, or (None, error message).
    """
    recipe_data = scrape_recipe_data(url)

    if recipe_data.get("error"):
        return None, f"Could not extract recipe: {recipe_data['error']}"
    if not recipe_data.get("ingredients"):
        return None, "No recipe data found on this page. Please enter manually."

    raw_ingredients_text = "\n".join(recipe_data["ingredients"])
    return {
        "name": recipe_data.get("name", ""),
        "ingredients_text": Recipe.clean_ingredients_with_ai(raw_ingredients_text),
        "notes": recipe_data.get("instructions", ""),
        "url": url,
    }, None


def _ingredient_key(ingredient: RecipeIngredient) -> tuple:
    return (
        (ingredient.ingredient_name or "").strip().lower(),
        ingredient.measurement or "unit",
        round(ingredient.quantity or 0, 3),
    )


def _describe_ingredient(ingredient: RecipeIngredient) -> str:
    return f"{format_quantity(ingredient.quantity)} {ingredient.measurement} {ingredient.ingredient_name}"


def _normalized(text: Optional[str]) -> str:
    return " ".join((text or "").split()).lower()


@recipes_bp.route("/extract-recipe-form", methods=["POST"])
@require_login
def extract_recipe_form() -> tuple[dict, int]:
    """
    Extract recipe data from URL using web scraping.

    Returns:
        JSON response with recipe data
    """
    url = request.form.get("url")

    if not url:
        return jsonify(
            {"success": False, "error": "URL is required for recipe extraction"}
        ), 400

    extracted_data, error = _scrape_and_clean(url)
    if error:
        return jsonify({"success": False, "error": error}), 400
    return jsonify({"success": True, "data": extracted_data})


@recipes_bp.route("/recipe/<int:recipe_id>/check", methods=["POST"])
@require_login
@limiter.limit("10 per minute")
def check_recipe(recipe_id: int) -> tuple[dict, int]:
    """
    Re-scrape a saved recipe's source page and compare it with what's stored.

    Nothing is saved here: the page shows the differences and the user applies
    them to the edit form, then saves with Update.

    Returns:
        JSON with the scraped form values, which fields differ, and the
        ingredient rows only on one side.
    """
    recipe = Recipe.query.get_or_404(recipe_id)

    user_household_ids = {h.id for h in g.user.get_households()}
    if recipe.user_id != g.user.id and recipe.household_id not in user_household_ids:
        return jsonify({"success": False, "error": "Unauthorized"}), 403

    url = (request.form.get("url") or recipe.url or "").strip()
    if not url:
        return jsonify(
            {"success": False, "error": "This recipe has no source URL to check against."}
        ), 400

    scraped, error = _scrape_and_clean(url)
    if error:
        return jsonify({"success": False, "error": error}), 400

    # Compare parsed rows, not text: stored rows read "2 cup flour" while the
    # source reads "2 cups all-purpose flour".
    scraped_rows = Recipe.build_ingredients(scraped["ingredients_text"])
    stored_keys = {_ingredient_key(i): i for i in recipe.recipe_ingredients}
    scraped_keys = {_ingredient_key(i): i for i in scraped_rows}

    missing = [_describe_ingredient(i) for k, i in scraped_keys.items() if k not in stored_keys]
    extra = [_describe_ingredient(i) for k, i in stored_keys.items() if k not in scraped_keys]

    changed = {
        "name": bool(scraped["name"]) and _normalized(scraped["name"]) != _normalized(recipe.name),
        "ingredients_text": bool(missing or extra),
        "notes": bool(scraped["notes"]) and _normalized(scraped["notes"]) != _normalized(recipe.notes),
    }

    return jsonify(
        {
            "success": True,
            "data": scraped,
            "changed": changed,
            "ingredients_missing": missing,
            "ingredients_extra": extra,
        }
    )


@recipes_bp.route("/standardize-ingredients", methods=["POST"])
@require_login
def standardize_ingredients() -> tuple[dict, int]:
    """
    Standardize ingredients using Claude.

    Returns:
        JSON response with standardized ingredients
    """
    ingredients_text = request.form.get("ingredients_text")

    if not ingredients_text:
        return jsonify({"success": False, "error": "Ingredients text is required"}), 400

    try:
        standardized_ingredients = Recipe.clean_ingredients_with_ai(
            ingredients_text
        )

        return jsonify(
            {
                "success": True,
                "data": {"standardized_ingredients": standardized_ingredients},
            }
        )

    except Exception as e:
        logger.error(f"Error standardizing ingredients: {e}", exc_info=True)
        return jsonify(
            {
                "success": False,
                "error": "Failed to standardize ingredients. Please try again.",
            }
        ), 500


@recipes_bp.route("/add_manual_ingredient", methods=["POST"])
@require_login
def add_manual_ingredient() -> tuple[dict, int]:
    """
    Add a manually entered ingredient to the pantry list.

    Returns:
        JSON response consumed by the client script
    """
    return add_ingredients(request.form.get("ingredient_text", "").strip())


def add_ingredients(ingredient_text: str) -> tuple[dict, int]:
    """Read typed text and add it to the current pantry list."""
    if not ingredient_text:
        return jsonify({"success": False, "error": "Please enter an ingredient"}), 400

    try:
        parsed_ingredients = Recipe.parse_ingredients(ingredient_text)
        if not parsed_ingredients:
            parsed_ingredients = parse_simple_ingredient(ingredient_text)

        if not parsed_ingredients:
            return (
                jsonify({"success": False, "error": 'Could not parse ingredient. Please use format like "2 cups flour" or just "pickles"'}),
                400,
            )

        grocery_list = g.grocery_list
        if not grocery_list and g.household:
            grocery_list = GroceryList(
                household_id=g.household.id,
                user_id=g.user.id,
                created_by_user_id=g.user.id,
                name="Household Pantry List",
                status="planning",
            )
            db.session.add(grocery_list)
            db.session.commit()
            session[CURR_GROCERY_LIST_KEY] = grocery_list.id
            g.grocery_list = grocery_list

        if not grocery_list:
            return (
                jsonify(
                    {
                        "success": False,
                        "error": "Unable to determine a pantry list for this household",
                    }
                ),
                500,
            )

        added_count = 0
        for ingredient_data in parsed_ingredients:
            quantity = parse_quantity_string(str(ingredient_data.get("quantity") or ""))
            if quantity is None:
                quantity = 1.0

            measurement = ingredient_data.get("measurement") or "unit"
            ingredient_name = (
                ingredient_data.get("ingredient_name")
                or ingredient_data.get("name")
                or ingredient_text
            )

            # Check for an existing entry with the same name in this grocery list.
            existing_items = (
                db.session.query(GroceryListItem, RecipeIngredient)
                .join(RecipeIngredient, GroceryListItem.recipe_ingredient_id == RecipeIngredient.id)
                .filter(
                    GroceryListItem.grocery_list_id == grocery_list.id,
                    RecipeIngredient.ingredient_name == ingredient_name,
                    # A checked item is already bought, and is deleted when
                    # shopping ends, so adding it again needs a new line
                    GroceryListItem.completed.is_(False),
                )
                .all()
            )

            merged = False
            for item, ri in existing_items:
                if ri.measurement == measurement:
                    # Same unit — sum the quantities.
                    ri.quantity = (ri.quantity or 0) + quantity
                    merged = True
                    break
                elif ri.measurement != "unit" and measurement == "unit":
                    # Existing has a real unit, new is vague — treat as 1 of that unit.
                    ri.quantity = (ri.quantity or 0) + quantity
                    merged = True
                    break
                elif ri.measurement == "unit" and measurement != "unit":
                    # Existing is vague, new has a real unit — upgrade and sum.
                    ri.measurement = measurement
                    ri.quantity = (ri.quantity or 0) + quantity
                    merged = True
                    break

            if merged:
                added_count += 1
                continue

            recipe_ingredient = RecipeIngredient(
                ingredient_name=ingredient_name,
                quantity=quantity,
                measurement=measurement,
            )
            db.session.add(recipe_ingredient)
            db.session.flush()

            grocery_list_item = GroceryListItem(
                grocery_list_id=grocery_list.id,
                recipe_ingredient_id=recipe_ingredient.id,
                added_by_user_id=g.user.id,
            )
            db.session.add(grocery_list_item)
            added_count += 1

        grocery_list.last_modified_by_user_id = g.user.id
        grocery_list.last_modified_at = get_est_now()

        db.session.commit()
        return (
            jsonify(
                {"success": True, "message": f"Added {added_count} ingredient{'s' if added_count != 1 else ''} to the list."}
            ),
            200,
        )

    except Exception as e:
        db.session.rollback()
        logger.error(f"Error adding manual ingredient: {e}", exc_info=True)
        return (
            jsonify({"success": False, "error": "Error adding ingredient. Please try again."}),
            500,
        )

@recipes_bp.route("/recipe/<int:recipe_id>/export", methods=["POST"])
@require_login
def export_recipe(recipe_id: int) -> Response:
    """Copy a recipe to one or more of the user's other households."""
    recipe = Recipe.query.get_or_404(recipe_id)

    if not g.household.is_user_member(g.user.id):
        flash("Unauthorized", "danger")
        return redirect(url_for("main.homepage"))

    household_ids = request.form.getlist("household_ids", type=int)
    if not household_ids:
        flash("Please select at least one household to export to.", "warning")
        return redirect(url_for("recipes.view_recipe", recipe_id=recipe_id))

    copied = 0
    for hid in household_ids:
        from models import HouseholdMember
        membership = HouseholdMember.query.filter_by(
            household_id=hid, user_id=g.user.id
        ).first()
        if not membership:
            continue

        existing = Recipe.query.filter_by(
            household_id=hid, name=recipe.name
        ).first()
        if existing:
            flash(f'"{recipe.name}" already exists in that household.', "warning")
            continue

        new_recipe = Recipe(
            user_id=g.user.id,
            household_id=hid,
            name=recipe.name,
            url=recipe.url,
            notes=recipe.notes,
            visibility="household",
        )
        for ri in recipe.recipe_ingredients:
            new_recipe.recipe_ingredients.append(
                RecipeIngredient(
                    ingredient_name=ri.ingredient_name,
                    quantity=ri.quantity,
                    measurement=ri.measurement,
                )
            )
        db.session.add(new_recipe)
        copied += 1

    if copied:
        db.session.commit()
        flash(f'Recipe exported to {copied} household{"s" if copied != 1 else ""}!', "success")
    return redirect(url_for("recipes.view_recipe", recipe_id=recipe_id))


@recipes_bp.route("/recipe/<int:recipe_id>/set-tags", methods=["POST"])
@require_login
def set_recipe_tags(recipe_id: int) -> Response:
    """Update the tags for a recipe (AJAX or form POST)."""
    recipe = Recipe.query.get_or_404(recipe_id)

    if not g.household or recipe.household_id != g.household.id:
        return jsonify({"success": False, "error": "Unauthorized"}), 403

    raw = request.form.get("tags", "")
    tag_names = [t.strip().lower() for t in raw.split(",") if t.strip()]

    # Clear existing tags and rebuild
    recipe.tags.clear()

    for name in tag_names:
        tag = RecipeTag.query.filter_by(
            household_id=g.household.id, name=name
        ).first()
        if not tag:
            tag = RecipeTag(household_id=g.household.id, name=name)
            db.session.add(tag)
            db.session.flush()
        recipe.tags.append(tag)

    try:
        db.session.commit()
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({"success": True, "tags": [t.name for t in recipe.tags]})
        flash("Tags updated!", "success")
    except Exception as e:
        db.session.rollback()
        logger.error(f"Error setting recipe tags: {e}", exc_info=True)
        flash("Error updating tags.", "danger")

    return redirect(url_for("recipes.view_recipe", recipe_id=recipe_id))


@recipes_bp.route("/pantry-staples/toggle", methods=["POST"])
@require_login
def toggle_pantry_staple() -> tuple[dict, int]:
    """Toggle an ingredient name as a household pantry staple."""
    if not g.household:
        return jsonify({"success": False, "error": "No household"}), 400

    ingredient_name = request.form.get("ingredient_name", "").strip().lower()
    if not ingredient_name:
        return jsonify({"success": False, "error": "No ingredient name"}), 400

    existing = PantryStaple.query.filter_by(
        household_id=g.household.id, ingredient_name=ingredient_name
    ).first()

    try:
        if existing:
            db.session.delete(existing)
            db.session.commit()
            return jsonify({"success": True, "is_staple": False})
        else:
            staple = PantryStaple(
                household_id=g.household.id, ingredient_name=ingredient_name
            )
            db.session.add(staple)
            db.session.commit()
            return jsonify({"success": True, "is_staple": True})
    except Exception as e:
        db.session.rollback()
        logger.error(f"Error toggling pantry staple: {e}", exc_info=True)
        return jsonify({"success": False, "error": "Database error"}), 500


@recipes_bp.route("/delete_ingredient", methods=["POST"])
@require_login
def delete_ingredient() -> tuple[dict, int]:
    """
    Delete a specific ingredient from the pantry list.

    Returns:
        JSON response
    """
    ingredient_id = request.form.get("ingredient_id")

    if not ingredient_id:
        return jsonify({"success": False, "error": "Invalid ingredient"}), 400

    ingredient = RecipeIngredient.query.get(ingredient_id)

    if not ingredient:
        return jsonify({"success": False, "error": "Ingredient not found"}), 404

    try:
        # Remove linked pantry list item first so foreign key constraint stays intact.
        if g.grocery_list:
            grocery_list_item = GroceryListItem.query.filter_by(
                grocery_list_id=g.grocery_list.id, recipe_ingredient_id=ingredient.id
            ).first()
            if grocery_list_item:
                db.session.delete(grocery_list_item)

        db.session.delete(ingredient)
        db.session.commit()
        return jsonify({"success": True})
    except Exception as e:
        db.session.rollback()
        logger.error(f"Error deleting ingredient: {e}", exc_info=True)
        return jsonify({"success": False, "error": "Failed to delete ingredient"}), 500
