"""Tests for the Kroger aisles shown in shopping mode."""

from datetime import timedelta

import pytest

from extensions import limiter
from kroger import KrogerAPIService
from models import GroceryListItem, KrogerAisle, RecipeIngredient
from utils import get_est_now

STORE = "02400123"


def _product(aisle, upc="1"):
    locations = [{"description": aisle}] if aisle else []
    return {"upc": upc, "description": "x", "aisleLocations": locations, "items": [{}]}


@pytest.fixture
def shop(authenticated_client, db_session, sample_household, sample_grocery_list):
    """A logged-in client whose household has a Kroger store."""
    sample_household.kroger_location_id = STORE
    sample_household.kroger_store_address = "1 Main St, Lexington"
    db_session.commit()
    with authenticated_client.session_transaction() as sess:
        sess["household_id"] = sample_household.id
        sess["curr_grocery_list_id"] = sample_grocery_list.id
    return authenticated_client


@pytest.fixture
def add_item(db_session, sample_grocery_list):
    def add(name):
        ingredient = RecipeIngredient(ingredient_name=name, quantity=1, measurement="unit")
        db_session.add(ingredient)
        db_session.flush()
        item = GroceryListItem(
            grocery_list_id=sample_grocery_list.id, recipe_ingredient_id=ingredient.id
        )
        db_session.add(item)
        db_session.commit()
        return item.id

    return add


@pytest.fixture
def searches(app, monkeypatch):
    """Fake Kroger: set searches.results[name]; a missing name is a failed search."""

    class Searches:
        results = {}
        calls = []

    fake = Searches()
    fake.results, fake.calls = {}, []

    def search(name, location_id, token):
        fake.calls.append((name, location_id, token))
        return fake.results.get(name)

    service = app.config["kroger_service"]
    monkeypatch.setattr(service, "get_app_token", lambda: "app-token")
    monkeypatch.setattr(service, "search_products", search)
    return fake


def _look_up(client, *item_ids):
    return client.post("/shopping-mode/aisles", json={"item_ids": list(item_ids)})


def test_looks_up_saves_and_shows_the_most_common_aisle(shop, add_item, searches):
    item_id = add_item("Butter")
    searches.results["butter"] = {
        "data": [_product("AISLE 7"), _product("DAIRY"), _product(""), _product("DAIRY")]
    }

    assert b"data-needs-aisle>" in shop.get("/shopping-mode").data
    reply = _look_up(shop, item_id).get_json()
    assert reply == {"aisles": {str(item_id): {"aisle": "DAIRY"}}}
    assert searches.calls == [("butter", STORE, "app-token")]

    page = shop.get("/shopping-mode").data
    assert b'aisle-heading">DAIRY<' in page
    assert b"Aisles are best guesses" in page
    assert b"Likely" not in page
    assert b"1 Main St, Lexington" in page
    assert b"data-needs-aisle>" not in page
    _look_up(shop, item_id)
    assert len(searches.calls) == 1


def test_no_listed_aisle_is_remembered_but_a_failed_search_is_not(shop, add_item, searches):
    unlisted, failed = add_item("saffron"), add_item("milk")
    searches.results["saffron"] = {"data": [_product("")]}

    reply = _look_up(shop, unlisted, failed).get_json()
    assert reply == {"aisles": {str(unlisted): {"aisle": ""}}}
    assert [row.ingredient_name for row in KrogerAisle.query.all()] == ["saffron"]


def test_old_aisles_are_looked_up_again(shop, add_item, searches, db_session, sample_household):
    item_id = add_item("milk")
    db_session.add(
        KrogerAisle(
            household_id=sample_household.id, location_id=STORE, ingredient_name="milk",
            aisle="AISLE 1", picked=True, updated_at=get_est_now() - timedelta(days=61),
        )
    )
    db_session.commit()
    searches.results["milk"] = {"data": [_product("DAIRY")]}

    assert _look_up(shop, item_id).get_json()["aisles"][str(item_id)]["aisle"] == "DAIRY"
    assert KrogerAisle.query.count() == 1


def test_list_is_grouped_by_aisle_in_walking_order(
    shop, add_item, db_session, sample_household
):
    aisles = {
        "eggs": "DAIRY", "rice": "AISLE 10", "soy sauce": "Aisle 2", "beans": "AISLE 2",
        "limes": "PRODUCE", "saffron": "", "bagels": "BAKERY", "steak": "MEAT",
        "ham": "DELI",
    }
    for name, aisle in aisles.items():
        add_item(name)
        db_session.add(
            KrogerAisle(household_id=sample_household.id, location_id=STORE,
                        ingredient_name=name, aisle=aisle)
        )
    add_item("not looked up")
    db_session.commit()

    page = shop.get("/shopping-mode").data.decode()
    order = [
        ">BAKERY<", "bagels", ">PRODUCE<", "limes", ">AISLE 2<", "beans", "soy sauce", ">AISLE 10<", "rice",
        ">DELI<", "ham", ">MEAT<", "steak", ">DAIRY<", "eggs", ">No aisle listed<", "not looked up", "saffron",
    ]
    positions = [page.index(text) for text in order]
    assert positions == sorted(positions)
    assert page.count('aisle-heading"') == 8


def test_no_headings_when_no_aisles_are_known(shop, add_item):
    add_item("milk")
    assert b'aisle-heading"' not in shop.get("/shopping-mode").data


def test_ignores_items_from_other_lists_and_bad_requests(shop, searches):
    assert _look_up(shop, 9999).get_json() == {"aisles": {}}
    assert searches.calls == []
    for body in ({}, [], {"item_ids": "1"}, {"item_ids": ["1"]}, {"item_ids": list(range(7))}):
        assert shop.post("/shopping-mode/aisles", json=body).status_code == 400


def test_without_a_store_it_says_how_to_get_aisles(
    shop, add_item, searches, db_session, sample_household
):
    sample_household.kroger_location_id = None
    db_session.commit()
    item_id = add_item("milk")

    page = shop.get("/shopping-mode").data
    assert b"pick your store once in Send to Kroger" in page
    assert b"data-needs-aisle>" not in page
    assert _look_up(shop, item_id).get_json() == {"aisles": {}}
    assert searches.calls == []


def test_send_to_kroger_remembers_the_store_and_picked_aisle(
    shop, add_item, db_session, sample_household
):
    add_item("Milk")
    with shop.session_transaction() as sess:
        sess["stores"] = [("9 Oak Ave", "Winchester", "02400999")]
    shop.post("/select-store", data={"store_id": "02400999"})
    db_session.refresh(sample_household)
    assert sample_household.kroger_location_id == "02400999"
    assert sample_household.kroger_store_address == "9 Oak Ave, Winchester"

    with shop.session_transaction() as sess:
        sess["current_ingredient_detail"] = {"name": "Milk"}
        sess["items_to_choose_from"] = [
            {"id": "a", "name": "Soy milk", "aisle": "AISLE 3"},
            {"id": "b", "name": "Whole milk", "aisle": "DAIRY"},
        ]
    shop.post("/item-choice", data={"product_id": "b", "quantity": "1"})

    page = shop.get("/shopping-mode").data
    assert b'aisle-heading">DAIRY<' in page
    assert b"Aisles are best guesses" not in page


def test_app_token_is_reused_until_it_expires(monkeypatch):
    service = KrogerAPIService("id", "secret")
    bodies = []

    class Reply:
        def json(self):
            return {"access_token": f"token-{len(bodies)}", "expires_in": 1800}

    def request(method, url, headers, data=None, params=None):
        bodies.append(data)
        return Reply()

    monkeypatch.setattr(service, "_make_request", request)
    assert service.get_app_token() == service.get_app_token() == "token-1"
    assert "grant_type=client_credentials" in bodies[0]
    service._app_token_expires_at = 0
    assert service.get_app_token() == "token-2"
    assert KrogerAPIService(None, None).get_app_token() is None


def test_a_long_shopping_trip_is_not_rate_limited(shop, add_item):
    item_id = add_item("milk")
    limiter.reset()
    try:
        for _ in range(60):
            assert shop.get("/shopping-mode").status_code == 200
            assert shop.get("/shopping-mode/state").status_code == 200
            assert shop.post(f"/shopping-mode/toggle/{item_id}").status_code == 200
    finally:
        limiter.reset()
