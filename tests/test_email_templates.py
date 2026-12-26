"""Tests for the shared email layout in templates/emails/."""

from types import SimpleNamespace

from utils import render_email


def _render(app, template, **context):
    with app.test_request_context("/", base_url="https://autocart.online/"):
        return render_email(template, **context)


def test_layout_has_brand_and_support_footer(app):
    html = _render(
        app,
        "emails/password_reset.html",
        username="Elle",
        reset_url="https://autocart.online/reset-password/abc",
        support_email="help@example.com",
    )
    assert "Auto Cart" in html
    assert "#0b5cad" in html  # brand blue from the design system
    assert "mailto:help@example.com" in html


def test_user_text_is_escaped(app):
    html = _render(
        app,
        "emails/meal_change.html",
        kind="assigned",
        recipient_name="<b>Elle</b>",
        household_name="Home",
        assigned_by_name="Sam",
        meal_name='<img src=x onerror="alert(1)">',
        formatted_date="Monday",
        meal_type="dinner",
        meal_plan_url="https://autocart.online/meal-plan",
    )
    assert "<b>Elle</b>" not in html
    assert "<img src=x" not in html
    assert "&lt;img src=x" in html


def test_recipe_notes_keep_line_breaks_but_not_markup(app):
    recipe = {
        "name": "Soup",
        "url": None,
        "ingredients": ["1 cup broth"],
        "notes": "Simmer.\n<script>x</script>",
    }
    html = _render(app, "emails/recipes.html", recipes=[recipe])
    assert "Simmer.<br>&lt;script&gt;" in html
    assert "<script>" not in html


def test_recipes_email_handles_no_recipes(app):
    html = _render(app, "emails/recipes.html", recipes=[])
    assert "No recipes selected." in html
