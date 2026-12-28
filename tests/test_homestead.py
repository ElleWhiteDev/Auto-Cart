"""Tests for the connection used by Homestead, the family dashboard app."""

from datetime import timedelta

import pytest

from extensions import limiter
from models import (
    GroceryList,
    GroceryListItem,
    HomesteadConnection,
    Household,
    HouseholdMember,
    MealPlanChange,
    MealPlanEntry,
    Recipe,
    RecipeIngredient,
    User,
)
from routes.homestead import new_connection_code
from utils import get_est_date

pytestmark = pytest.mark.integration

API = "/api/homestead"


class Api:
    def __init__(self, client, code):
        self.client, self.headers = client, {"Authorization": f"Bearer {code}"}

    def __call__(self, method, path, body=None):
        return self.client.open(API + path, method=method, json=body, headers=self.headers)


@pytest.fixture
def api(client, sample_user, sample_household, sample_grocery_list):
    return Api(client, new_connection_code(sample_household.id, sample_user.id))


@pytest.fixture
def neighbors(db_session):
    """Another household with a list, an item, a recipe and a meal."""
    user = User(username="neighbor", email="neighbor@example.com", password="x")
    household = Household(name="Neighbors")
    db_session.add_all([user, household])
    db_session.flush()
    grocery_list = GroceryList(household_id=household.id, name="Theirs")
    recipe = Recipe(household_id=household.id, user_id=user.id, name="Secret stew")
    meal = MealPlanEntry(household_id=household.id, custom_meal_name="Theirs",
                         date=get_est_date(), meal_type="dinner")
    db_session.add_all([grocery_list, recipe, meal])
    db_session.commit()
    return {"list": grocery_list.id, "recipe": recipe.id, "meal": meal.id,
            "item": _add_item(db_session, grocery_list).id}


@pytest.fixture
def no_ai(monkeypatch):
    def parse(text, **kwargs):
        return [{"quantity": "1", "measurement": "unit", "ingredient_name": text}]

    monkeypatch.setattr(Recipe, "parse_ingredients", parse)


def _add_item(session, grocery_list, name="rice", quantity=2, measurement="cups"):
    ingredient = RecipeIngredient(ingredient_name=name, quantity=quantity, measurement=measurement)
    session.add(ingredient)
    session.flush()
    item = GroceryListItem(grocery_list_id=grocery_list.id, recipe_ingredient_id=ingredient.id)
    session.add(item)
    session.commit()
    return item


def test_needs_a_working_code(client, authenticated_client, sample_household):
    for headers in ({}, {"Authorization": "Bearer nope"}, {"Authorization": "Bearer "}):
        # Even in a browser that's logged in to Auto-Cart
        assert authenticated_client.get(API + "/state", headers=headers).status_code == 401


def test_connect_replace_and_disconnect(authenticated_client, sample_household):
    def connect():
        page = authenticated_client.post("/household/homestead/connect")
        assert page.headers["Cache-Control"] == "no-store"
        return page.text.split('id="homestead-code" value="')[1].split('"')[0]

    first = connect()
    assert first not in HomesteadConnection.query.one().code_hash
    assert Api(authenticated_client, first)("GET", "/state").status_code == 200
    second = connect()
    assert Api(authenticated_client, first)("GET", "/state").status_code == 401
    assert Api(authenticated_client, second)("GET", "/state").status_code == 200
    assert b"Make a new code" in authenticated_client.get("/household/settings").data
    authenticated_client.post("/household/homestead/disconnect")
    assert Api(authenticated_client, second)("GET", "/state").status_code == 401


def test_only_owners_can_connect(authenticated_client, db_session, sample_household):
    HouseholdMember.query.one().role = "member"
    db_session.commit()
    authenticated_client.post("/household/homestead/connect")
    assert HomesteadConnection.query.count() == 0


def test_code_stops_when_its_person_leaves(api, db_session):
    db_session.delete(HouseholdMember.query.one())
    db_session.commit()
    assert api("GET", "/state").status_code == 401


def test_state_covers_seven_days_from_today(api, db_session, sample_household):
    today = get_est_date()
    for offset in (-1, 0, 6, 7):
        db_session.add(MealPlanEntry(household_id=sample_household.id, custom_meal_name=f"day {offset}",
                                     date=today + timedelta(days=offset), meal_type="dinner"))
    db_session.commit()
    state = api("GET", "/state").get_json()
    assert state["days"][0]["date"] == state["today"] == today.isoformat()
    assert [m["name"] for d in state["days"] for m in d["meals"]] == ["day 0", "day 6"]


def test_choosing_a_list(api, db_session, sample_household, neighbors):
    second = GroceryList(household_id=sample_household.id, name="Christmas week")
    db_session.add(second)
    db_session.commit()
    second_id = second.id
    state = api("GET", f"/state?list={second_id}").get_json()
    assert state["list"]["id"] == second_id
    assert [row["name"] for row in state["lists"]] == ["Christmas week", "Test Pantry List"]
    for wrong in (neighbors["list"], 9999, "x"):
        assert api("GET", f"/state?list={wrong}").get_json()["list"]["name"] != "Theirs"


def test_check_sets_rather_than_toggles(api, db_session, sample_grocery_list):
    path = f"/items/{_add_item(db_session, sample_grocery_list).id}"
    for checked in (True, True, False):
        item = api("POST", path, {"checked": checked}).get_json()["list"]["items"][0]
        assert (item["checked"], item["amount"]) == (checked, "2 cups")
    assert api("POST", path, {}).status_code == 400
    assert api("POST", path, [1]).status_code == 400


def test_adding_a_checked_item_again_makes_a_new_line(api, db_session, sample_grocery_list, no_ai):
    _add_item(db_session, sample_grocery_list, "milk", 2, "unit").completed = True
    db_session.commit()
    for _ in range(2):  # the second one adds to the new, unchecked line
        state = api("POST", "/items", {"text": "milk"}).get_json()
    assert [(i["amount"], i["checked"]) for i in state["list"]["items"]] == [("2", True), ("2", False)]


def test_rate_limits(api, no_ai):
    limiter.reset()
    statuses = [api("POST", "/items", {"text": "milk"}).status_code for _ in range(11)]
    assert statuses == [200] * 10 + [429]
    # Asking for changes isn't caught by the site-wide 50 per hour
    assert {api("GET", "/state").status_code for _ in range(60)} == {200}
    limiter.reset()


def test_meals(api, sample_recipe):
    today = get_est_date().isoformat()
    api("POST", "/meals", {"date": today, "type": "lunch", "name": "Leftovers"})
    state = api("POST", "/meals", {"date": today, "type": "dinner", "recipe_id": sample_recipe.id}).get_json()
    meals = state["days"][0]["meals"]
    assert [m["name"] for m in meals] == ["Leftovers", "Test Recipe"]
    state = api("DELETE", f"/meals/{meals[0]['id']}").get_json()
    assert [m["name"] for m in state["days"][0]["meals"]] == ["Test Recipe"]
    assert [c.change_type for c in MealPlanChange.query.order_by(MealPlanChange.id)] == ["added", "added", "deleted"]


def test_meals_can_have_cooks(api, db_session, sample_user, sample_household, neighbors, monkeypatch):
    sent = []
    monkeypatch.setattr("routes.meal_plan.send_chef_assigned_to_meal_email",
                        lambda **email: sent.append((email["recipient_name"], email["meal_name"])))
    for name, wants_email in (("alex", True), ("bo", False)):
        user = User(username=name, email=f"{name}@example.com", password="x")
        db_session.add(user)
        db_session.flush()
        db_session.add(HouseholdMember(household_id=sample_household.id, user_id=user.id, role="member",
                                       receive_chef_assignment_emails=wants_email))
    db_session.commit()
    ids = {m["name"]: m["id"] for m in api("GET", "/state").get_json()["members"]}
    assert set(ids) == {"alex", "bo", sample_user.username}
    meal = {"date": get_est_date().isoformat(), "type": "dinner", "name": "Soup"}
    state = api("POST", "/meals", {**meal, "cook_ids": [*ids.values(), ids["alex"]]}).get_json()
    assert sorted(state["days"][0]["meals"][0]["cooks"]) == sorted(ids)
    # Not the person who's connected, nor anyone who turned these emails off
    assert sent == [("alex", "Soup")]
    stranger = User.query.filter_by(username="neighbor").one().id
    for bad in ([stranger], ["x"], "x", [ids["alex"], 9999]):
        assert api("POST", "/meals", {**meal, "cook_ids": bad}).status_code == 400
    assert MealPlanEntry.query.filter_by(household_id=sample_household.id).count() == 1


@pytest.mark.parametrize("bad", [{"date": "nope"}, {"type": "brunch"}, {"name": "  "}])
def test_add_meal_rejects_bad_input(api, bad):
    data = {"date": get_est_date().isoformat(), "type": "dinner", "name": "Soup", **bad}
    assert api("POST", "/meals", data).status_code == 400


def test_other_households_are_off_limits(api, db_session, neighbors):
    today = get_est_date().isoformat()
    api("POST", f"/items/{neighbors['item']}?list={neighbors['list']}", {"checked": True})
    api("DELETE", f"/meals/{neighbors['meal']}")
    for recipe_id in (neighbors["recipe"], "x"):
        body = {"date": today, "type": "dinner", "recipe_id": recipe_id}
        assert api("POST", "/meals", body).status_code == 404
    assert api("GET", "/recipes").get_json() == []
    db_session.expire_all()
    assert db_session.get(GroceryListItem, neighbors["item"]).completed is False
    assert db_session.get(MealPlanEntry, neighbors["meal"]) is not None
