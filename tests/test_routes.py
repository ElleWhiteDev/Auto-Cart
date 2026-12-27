"""Integration tests for route handlers.

Tests HTTP endpoints including authentication, recipe management, and pantry lists.
"""

from datetime import date, datetime, timezone

import pytest

from models import (
    Household,
    MealPlanEntry,
    MealPlanChange,
    RecipeIngredient,
    GroceryListItem,
    HouseholdMember,
    User,
)


def _alexa_request_payload(request_body, access_token=None):
    """Build a valid Alexa-style request payload for tests."""

    session = {
        "new": False,
        "sessionId": "SessionId.test-session",
        "application": {"applicationId": "amzn1.ask.skill.test-skill"},
        "user": {},
    }
    if access_token:
        session["user"]["accessToken"] = access_token

    payload = {
        "version": "1.0",
        "session": session,
        "request": {
            **request_body,
            "requestId": "EdwRequestId.test-request",
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        },
    }
    return payload


@pytest.mark.integration
class TestAuthRoutes:
    """Tests for authentication routes."""

    @pytest.mark.parametrize(
        "path",
        [
            "/alexa/authorize",
            "/api/alexa/authorize",
            "/api/alex/authorize",
        ],
    )
    def test_alexa_authorize_paths_load_login_page(self, client, path):
        """Test Alexa account linking aliases all serve the login page."""
        response = client.get(
            f"{path}?redirect_uri=https://pitangui.amazon.com/api/skill/link/M2TESTVENDOR"
            "&state=test&client_id=autocart-alexa"
        )

        assert response.status_code == 200
        assert b"login" in response.data.lower() or b"sign in" in response.data.lower()

    def test_login_page_loads(self, client):
        """Test that login page loads successfully."""
        response = client.get("/login")
        assert response.status_code == 200
        assert b"login" in response.data.lower() or b"sign in" in response.data.lower()

    def test_register_page_loads(self, client):
        """Test that registration page loads successfully."""
        response = client.get('/register')
        assert response.status_code == 200
        assert b'register' in response.data.lower() or b'sign up' in response.data.lower()

    def test_login_with_valid_credentials(self, client, sample_user):
        """Test logging in with valid credentials."""
        response = client.post(
            "/login",
            data={"username": "testuser", "password": "password123"},
            follow_redirects=True,
        )

        # Should redirect to home page after successful login
        assert response.status_code == 200

    def test_login_with_invalid_credentials(self, client):
        """Test logging in with invalid credentials."""
        response = client.post(
            "/login",
            data={"username": "nonexistent", "password": "wrongpassword"},
            follow_redirects=True,
        )

        # Should show error message
        assert response.status_code == 200
        assert b'invalid' in response.data.lower() or b'error' in response.data.lower()

    def test_logout(self, authenticated_client):
        """Test logging out."""
        response = authenticated_client.get("/logout", follow_redirects=True)
        assert response.status_code == 200


@pytest.mark.integration
class TestHouseholdRoutes:
    """Tests for household setup and membership routes."""

    def test_household_setup_join_requires_owner_email(self, authenticated_client):
        """Joining a household should require the owner's email."""
        response = authenticated_client.post(
            "/household/setup",
            data={"action": "join", "owner_email": ""},
            follow_redirects=True,
        )

        assert response.status_code == 200
        assert b"Please enter the household owner&#39;s email" in response.data

    def test_household_setup_join_by_owner_email(
        self, authenticated_client, db_session, sample_user
    ):
        """Joining by owner email should add the current user to that household."""
        owner = User(
            username="owneruser",
            email="owner@example.com",
            password=sample_user.password,
        )
        db_session.add(owner)
        db_session.flush()

        household = Household(name="Owner Household")
        db_session.add(household)
        db_session.flush()

        db_session.add(
            HouseholdMember(
                household_id=household.id,
                user_id=owner.id,
                role="owner",
            )
        )
        db_session.commit()

        response = authenticated_client.post(
            "/household/setup",
            data={"action": "join", "owner_email": "OWNER@EXAMPLE.COM"},
            follow_redirects=False,
        )

        membership = HouseholdMember.query.filter_by(
            household_id=household.id,
            user_id=sample_user.id,
        ).first()

        assert response.status_code == 302
        assert response.headers["Location"].endswith("/")
        assert membership is not None
        assert membership.role == "member"

        with authenticated_client.session_transaction() as session:
            assert session["household_id"] == household.id


@pytest.mark.integration
class TestAlexaRoutes:
    """Tests for Alexa webhook and fulfillment routing."""

    def test_alexa_webhook_launch_request_returns_welcome(self, client):
        response = client.post(
            "/api/alexa/webhook",
            json=_alexa_request_payload({"type": "LaunchRequest"}),
        )

        assert response.status_code == 200
        data = response.get_json()
        assert "Welcome to Auto Pantry" in data["response"]["outputSpeech"]["text"]
        assert data["response"]["shouldEndSession"] is False

    def test_alexa_webhook_add_item_intent_adds_item_to_list(
        self,
        client,
        db_session,
        monkeypatch,
        sample_user,
        sample_grocery_list,
    ):
        sample_user.alexa_access_token = "test-alexa-token"
        sample_user.alexa_default_grocery_list_id = sample_grocery_list.id
        db_session.commit()

        response = client.post(
            "/api/alexa/webhook",
            json=_alexa_request_payload(
                {
                    "type": "IntentRequest",
                    "intent": {
                        "name": "AddItemIntent",
                        "slots": {
                            "item": {"name": "item", "value": "bananas"},
                        },
                    },
                },
                access_token=sample_user.alexa_access_token,
            ),
        )

        assert response.status_code == 200
        data = response.get_json()
        assert "Added bananas" in data["response"]["outputSpeech"]["text"]

        items = GroceryListItem.query.filter_by(
            grocery_list_id=sample_grocery_list.id,
            completed=False,
        ).all()
        assert len(items) == 1
        assert items[0].recipe_ingredient.ingredient_name == "bananas"

    def test_alexa_webhook_add_item_with_quantity_and_unit_merges(
        self,
        client,
        db_session,
        monkeypatch,
        sample_user,
        sample_grocery_list,
    ):
        """'add two pounds of onions' twice sums into one 4 lb item, no AI calls."""
        sample_user.alexa_access_token = "test-alexa-token"
        sample_user.alexa_default_grocery_list_id = sample_grocery_list.id
        db_session.commit()

        def fail(*args, **kwargs):
            raise AssertionError("Alexa add path must not call the AI")

        monkeypatch.setattr("models._ask_claude", fail)

        payload = _alexa_request_payload(
            {
                "type": "IntentRequest",
                "intent": {
                    "name": "AddItemIntent",
                    "slots": {
                        "quantity": {"name": "quantity", "value": "2"},
                        "measurement": {
                            "name": "measurement",
                            "value": "pounds",
                            "resolutions": {
                                "resolutionsPerAuthority": [
                                    {
                                        "status": {"code": "ER_SUCCESS_MATCH"},
                                        "values": [
                                            {"value": {"name": "lb", "id": "lb"}}
                                        ],
                                    }
                                ]
                            },
                        },
                        "item": {"name": "item", "value": "onions"},
                    },
                },
            },
            access_token=sample_user.alexa_access_token,
        )

        response = client.post("/api/alexa/webhook", json=payload)
        assert response.status_code == 200
        assert (
            "Added 2 lb of onion"
            in response.get_json()["response"]["outputSpeech"]["text"]
        )

        payload["request"]["timestamp"] = (
            datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        )
        client.post("/api/alexa/webhook", json=payload)

        items = GroceryListItem.query.filter_by(
            grocery_list_id=sample_grocery_list.id
        ).all()
        assert len(items) == 1
        assert items[0].recipe_ingredient.ingredient_name == "onion"
        assert items[0].recipe_ingredient.measurement == "lb"
        assert items[0].recipe_ingredient.quantity == 4.0

    @staticmethod
    def _say_add(client, token, item, quantity=None, unit=None):
        """Post an AddItemIntent the way Alexa sends it; return the spoken reply."""
        slots = {"item": {"name": "item", "value": item}}
        if quantity:
            slots["quantity"] = {"name": "quantity", "value": quantity}
        if unit:
            slots["measurement"] = {
                "name": "measurement",
                "value": unit,
                "resolutions": {
                    "resolutionsPerAuthority": [
                        {
                            "status": {"code": "ER_SUCCESS_MATCH"},
                            "values": [{"value": {"name": unit, "id": unit}}],
                        }
                    ]
                },
            }
        payload = _alexa_request_payload(
            {"type": "IntentRequest", "intent": {"name": "AddItemIntent", "slots": slots}},
            access_token=token,
        )
        response = client.post("/api/alexa/webhook", json=payload)
        assert response.status_code == 200
        return response.get_json()["response"]["outputSpeech"]["text"]

    @pytest.fixture
    def alexa_user(self, db_session, sample_user, sample_grocery_list):
        sample_user.alexa_access_token = "test-alexa-token"
        sample_user.alexa_default_grocery_list_id = sample_grocery_list.id
        db_session.commit()
        return sample_user

    def _list_items(self, grocery_list):
        return [
            (i.recipe_ingredient.quantity, i.recipe_ingredient.measurement,
             i.recipe_ingredient.ingredient_name)
            for i in GroceryListItem.query.filter_by(grocery_list_id=grocery_list.id)
        ]

    def test_alexa_add_keeps_grocery_units_like_gallon(
        self, client, alexa_user, sample_grocery_list
    ):
        """'a gallon of milk' is 1 gallon milk, not '1 unit gallon milk'."""
        speech = self._say_add(client, "test-alexa-token", "milk", "1", "gallon")
        assert "Added 1 gallon of milk" in speech

        speech = self._say_add(client, "test-alexa-token", "milk", "1", "gallons")
        assert "Added 1 gallon of milk" in speech

        assert self._list_items(sample_grocery_list) == [(2.0, "gallon", "milk")]

    def test_alexa_add_speaks_plural_units(self, client, alexa_user):
        speech = self._say_add(client, "test-alexa-token", "cereal", "2", "box")
        assert "Added 2 boxes of cereal" in speech

    def test_alexa_add_folds_unknown_unit_words_into_name(
        self, client, alexa_user, sample_grocery_list
    ):
        """A word that isn't a unit stays in the item name, counted as units."""
        self._say_add(client, "test-alexa-token", "tortillas", "2", "stacks")
        assert self._list_items(sample_grocery_list) == [(2.0, "unit", "stacks tortillas")]

    @pytest.mark.parametrize(
        "first, second",
        [
            ("banana", "bananas"),
            ("bananas", "banana"),
            ("strawberry", "strawberries"),
            ("potato", "potatoes"),
            ("peach", "peaches"),
            ("cookie", "cookies"),
        ],
    )
    def test_alexa_add_merges_singular_and_plural(
        self, client, alexa_user, sample_grocery_list, first, second
    ):
        self._say_add(client, "test-alexa-token", first, "1")
        self._say_add(client, "test-alexa-token", second, "2")

        items = self._list_items(sample_grocery_list)
        assert len(items) == 1
        quantity, measurement, name = items[0]
        assert (quantity, measurement) == (3.0, "unit")
        # More than one, so it's shown with the plural that was said
        plural = second if second.endswith("s") else first
        assert name == plural

    def test_alexa_add_keeps_different_items_apart(
        self, client, alexa_user, sample_grocery_list
    ):
        """Matching only ignores plurals, not real differences."""
        for item in ("hummus", "glass noodles", "red onion", "onion"):
            self._say_add(client, "test-alexa-token", item)
        assert len(self._list_items(sample_grocery_list)) == 4

    @pytest.mark.parametrize(
        "item, quantity, unit, expected",
        [
            ("pork and beef", None, None, [(1, "unit", "pork"), (1, "unit", "beef")]),
            (
                "milk, eggs, and bread", None, None,
                [(1, "unit", "milk"), (1, "unit", "eggs"), (1, "unit", "bread")],
            ),
            # Slots belong to the first item; later amounts come from the text
            (
                "pork and three onions", "2", "lb",
                [(2, "lb", "pork"), (3, "unit", "onion")],
            ),
            (
                "milk and a dozen eggs and two and a half pounds of beef", "1", "gallon",
                [(1, "gallon", "milk"), (1, "dozen", "eggs"), (2.5, "lb", "beef")],
            ),
            ("milk and a can opener", None, None,
             [(1, "unit", "milk"), (1, "unit", "can opener")]),
            ("milk and milk", None, None, [(2, "unit", "milk")]),
            # "and" inside a single item
            ("mac and cheese", None, None, [(1, "unit", "mac and cheese")]),
            ("half and half and milk", None, None,
             [(1, "unit", "half and half"), (1, "unit", "milk")]),
            ("milk and half and half", None, None,
             [(1, "unit", "milk"), (1, "unit", "half and half")]),
            ("salt and vinegar chips", None, None,
             [(1, "unit", "salt and vinegar chips")]),
            ("salt and vinegar", None, None,
             [(1, "unit", "salt"), (1, "unit", "vinegar")]),
            ("candy and brandy", None, None,
             [(1, "unit", "candy"), (1, "unit", "brandy")]),
        ],
    )
    def test_alexa_add_splits_several_items(
        self, client, alexa_user, sample_grocery_list, item, quantity, unit, expected
    ):
        self._say_add(client, "test-alexa-token", item, quantity, unit)
        assert self._list_items(sample_grocery_list) == expected

    def test_alexa_add_speaks_every_item(self, client, alexa_user):
        speech = self._say_add(client, "test-alexa-token", "pork and beef")
        assert "Added pork and beef to" in speech
        speech = self._say_add(client, "test-alexa-token", "milk and rice and corn")
        assert "Added milk, rice, and corn to" in speech

    def test_alexa_read_list_speaks_whole_numbers_and_units(
        self, client, db_session, alexa_user, sample_grocery_list
    ):
        """Reads '2 lb of onion', not '2.0 lb of onion'."""
        self._say_add(client, "test-alexa-token", "onions", "2", "lb")
        self._say_add(client, "test-alexa-token", "milk", "2", "gallon")
        self._say_add(client, "test-alexa-token", "bananas", "6")

        response = client.post(
            "/api/alexa/webhook",
            json=_alexa_request_payload(
                {"type": "IntentRequest", "intent": {"name": "ReadListIntent", "slots": {}}},
                access_token="test-alexa-token",
            ),
        )
        speech = response.get_json()["response"]["outputSpeech"]["text"]
        assert "2 lb of onion" in speech
        assert "2 gallons of milk" in speech
        assert "6 bananas" in speech
        assert ".0" not in speech

    def test_alexa_webhook_read_list_intent_reads_existing_items(
        self,
        client,
        db_session,
        sample_user,
        sample_grocery_list,
    ):
        sample_user.alexa_access_token = "test-alexa-token"
        sample_user.alexa_default_grocery_list_id = sample_grocery_list.id

        ingredient = RecipeIngredient(
            ingredient_name="milk",
            quantity=2.0,
            measurement="unit",
        )
        db_session.add(ingredient)
        db_session.flush()

        list_item = GroceryListItem(
            grocery_list_id=sample_grocery_list.id,
            recipe_ingredient_id=ingredient.id,
            added_by_user_id=sample_user.id,
            completed=False,
        )
        db_session.add(list_item)
        db_session.commit()

        response = client.post(
            "/api/alexa/webhook",
            json=_alexa_request_payload(
                {
                    "type": "IntentRequest",
                    "intent": {"name": "ReadListIntent", "slots": {}},
                },
                access_token=sample_user.alexa_access_token,
            ),
        )

        assert response.status_code == 200
        data = response.get_json()
        assert (
            "You have 1 item on your list" in data["response"]["outputSpeech"]["text"]
        )
        assert "milk" in data["response"]["outputSpeech"]["text"]

    def test_alexa_webhook_add_item_requires_linked_account(self, client):
        response = client.post(
            "/api/alexa/webhook",
            json=_alexa_request_payload(
                {
                    "type": "IntentRequest",
                    "intent": {
                        "name": "AddItemIntent",
                        "slots": {
                            "item": {"name": "item", "value": "bananas"},
                        },
                    },
                }
            ),
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["response"]["card"]["type"] == "LinkAccount"


@pytest.mark.integration
class TestRecipeRoutes:
    """Tests for recipe management routes."""

    def test_home_page_requires_login(self, client):
        """Test that home page redirects to login when not authenticated."""
        response = client.get('/')
        # Should redirect to login
        assert response.status_code in [302, 401] or b'login' in response.data.lower()

    def test_home_page_loads_when_authenticated(
        self, authenticated_client, sample_household
    ):
        """Test that authenticated users can access home page."""
        with authenticated_client.session_transaction() as sess:
            sess["curr_household_id"] = sample_household.id

        response = authenticated_client.get('/')
        assert response.status_code == 200

    def test_add_recipe_page_loads(self, authenticated_client, sample_household):
        """Test that add recipe endpoint is reachable for authenticated users."""
        with authenticated_client.session_transaction() as sess:
            sess["curr_household_id"] = sample_household.id

        response = authenticated_client.post('/add-recipe', data={
            'name': 'Test recipe',
            'ingredients_text': '1 cup flour',
            'url': '',
            'notes': ''
        })
        # Endpoint may redirect after processing form submission
        assert response.status_code in [200, 302]


@pytest.mark.integration
class TestGroceryListRoutes:
    """Tests for pantry list routes."""

    def test_create_grocery_list_requires_auth(self, client):
        """Test that creating pantry list requires authentication."""
        response = client.post("/grocery-list/create", data={"list_name": "Test List"})
        # Should redirect to login or return 401
        assert response.status_code in [302, 401]

    def test_grocery_list_api_requires_auth(self, client):
        """Test that pantry list API endpoints require authentication."""
        response = client.get('/api/grocery-list/1/state')
        # Should require authentication
        assert response.status_code in [302, 401] or b'login' in response.data.lower()

    def test_send_email_route_handles_missing_recipients(
        self, authenticated_client, sample_household, sample_grocery_list
    ):
        """Test grocery email route exists and redirects back to the email modal."""
        with authenticated_client.session_transaction() as sess:
            sess["curr_household_id"] = sample_household.id
            sess["curr_grocery_list_id"] = sample_grocery_list.id

        response = authenticated_client.post(
            "/send-email",
            data={"custom_email": "", "email_type": "list_and_recipes"},
            follow_redirects=False,
        )

        assert response.status_code == 302
        assert response.headers["Location"].endswith("/#email-modal")

    def test_shopping_mode_renders_start_shopping_modal_with_household_members(
        self,
        authenticated_client,
        db_session,
        sample_household,
        sample_grocery_list,
        sample_user,
    ):
        """Shopping mode should expose the new notify-and-add-items start modal."""
        household_member_user = User(
            username="shopmate",
            email="shopmate@example.com",
            password=sample_user.password,
        )
        db_session.add(household_member_user)
        db_session.flush()
        db_session.add(
            HouseholdMember(
                household_id=sample_household.id,
                user_id=household_member_user.id,
                role="member",
            )
        )
        db_session.commit()

        with authenticated_client.session_transaction() as sess:
            sess["curr_household_id"] = sample_household.id
            sess["curr_grocery_list_id"] = sample_grocery_list.id
            sess["curr_user"] = sample_user.id

        response = authenticated_client.get("/shopping-mode")

        assert response.status_code == 200
        assert b"Notify household members" in response.data
        assert b"last chance to request anything" in response.data.lower()
        assert b"Last-minute items" not in response.data
        assert b"shopmate@example.com" in response.data
        assert b"/shopping-mode/state" in response.data
        assert b"This list was updated. Refreshing" in response.data

    def test_shopping_mode_state_signature_changes_when_list_changes(
        self,
        authenticated_client,
        db_session,
        sample_household,
        sample_grocery_list,
        sample_user,
    ):
        """Shopping mode polling state should change when the list contents change."""
        ingredient = RecipeIngredient(
            ingredient_name="milk",
            quantity=1,
            measurement="unit",
        )
        db_session.add(ingredient)
        db_session.flush()
        db_session.add(
            GroceryListItem(
                grocery_list_id=sample_grocery_list.id,
                recipe_ingredient_id=ingredient.id,
                added_by_user_id=sample_user.id,
            )
        )
        db_session.commit()

        with authenticated_client.session_transaction() as sess:
            sess["curr_household_id"] = sample_household.id
            sess["curr_grocery_list_id"] = sample_grocery_list.id
            sess["curr_user"] = sample_user.id

        initial_response = authenticated_client.get("/shopping-mode/state")
        initial_payload = initial_response.get_json()

        extra_ingredient = RecipeIngredient(
            ingredient_name="bread",
            quantity=2,
            measurement="loaf",
        )
        db_session.add(extra_ingredient)
        db_session.flush()
        db_session.add(
            GroceryListItem(
                grocery_list_id=sample_grocery_list.id,
                recipe_ingredient_id=extra_ingredient.id,
                added_by_user_id=sample_user.id,
            )
        )
        db_session.commit()

        updated_response = authenticated_client.get("/shopping-mode/state")
        updated_payload = updated_response.get_json()

        assert initial_response.status_code == 200
        assert updated_response.status_code == 200
        assert initial_payload["list_available"] is True
        assert updated_payload["list_available"] is True
        assert initial_payload["total_items"] == 1
        assert updated_payload["total_items"] == 2
        assert initial_payload["signature"] != updated_payload["signature"]

    def test_start_shopping_sends_notifications_without_adding_items(
        self,
        authenticated_client,
        db_session,
        monkeypatch,
        sample_household,
        sample_grocery_list,
        sample_user,
    ):
        """Starting shopping should only notify valid household recipients."""
        household_member_user = User(
            username="shopmate",
            email="shopmate@example.com",
            password=sample_user.password,
        )
        outsider_user = User(
            username="outsider",
            email="outsider@example.com",
            password=sample_user.password,
        )
        db_session.add_all([household_member_user, outsider_user])
        db_session.flush()
        db_session.add(
            HouseholdMember(
                household_id=sample_household.id,
                user_id=household_member_user.id,
                role="member",
            )
        )
        db_session.commit()

        sent_messages = []

        monkeypatch.setattr("routes.grocery.mail.send", sent_messages.append)

        with authenticated_client.session_transaction() as sess:
            sess["curr_household_id"] = sample_household.id
            sess["curr_grocery_list_id"] = sample_grocery_list.id
            sess["curr_user"] = sample_user.id

        response = authenticated_client.post(
            "/shopping-mode/start",
            data={
                "email_recipient_ids": [
                    str(household_member_user.id),
                    str(sample_user.id),
                    str(outsider_user.id),
                    "not-a-user-id",
                ]
            },
            follow_redirects=False,
        )

        assert response.status_code == 302
        assert response.headers["Location"].endswith("/shopping-mode")

        db_session.refresh(sample_grocery_list)
        assert sample_grocery_list.status == "shopping"
        assert sample_grocery_list.shopping_user_id == sample_user.id
        assert (
            GroceryListItem.query.filter_by(
                grocery_list_id=sample_grocery_list.id
            ).count()
            == 0
        )

        assert len(sent_messages) == 1
        assert sent_messages[0].recipients == ["shopmate@example.com"]
        assert "started shopping" in sent_messages[0].subject.lower()
        assert "last chance to add items to the list" in sent_messages[0].body.lower()
        assert sample_user.username in sent_messages[0].body

    def test_meal_plan_add_to_list_sets_selected_recipe_ids(
        self,
        authenticated_client,
        db_session,
        monkeypatch,
        sample_household,
        sample_grocery_list,
        sample_recipe,
        sample_user,
    ):
        """Meal-plan add-to-list should seed the same selected recipes used by the email modal."""
        meal_entry = MealPlanEntry(
            household_id=sample_household.id,
            recipe_id=sample_recipe.id,
            date=date.today(),
            meal_type="dinner",
        )
        db_session.add(meal_entry)
        db_session.commit()

        monkeypatch.setattr(
            "models.GroceryList.update_grocery_list",
            lambda *args, **kwargs: None,
        )

        with authenticated_client.session_transaction() as sess:
            sess["curr_household_id"] = sample_household.id
            sess["curr_grocery_list_id"] = sample_grocery_list.id
            sess["curr_user"] = sample_user.id

        response = authenticated_client.post(
            "/meal-plan/add-to-list",
            data={"week_offset": "0"},
            follow_redirects=False,
        )

        assert response.status_code == 302
        assert response.headers["Location"].endswith("/")

        with authenticated_client.session_transaction() as sess:
            assert sess["selected_recipe_ids"] == [str(sample_recipe.id)]


@pytest.mark.integration
class TestMealPlanRoutes:
    """Tests for meal plan routes."""

    @pytest.mark.parametrize("meal_type, celebrates", [("dinner", True), ("lunch", False)])
    @pytest.mark.parametrize("via", ["form", "similar_recipes"])
    def test_planning_a_dinner_celebrates_once(
        self, authenticated_client, sample_household, sample_recipe, via, meal_type, celebrates
    ):
        """Each planned dinner flags confetti for the next page view only."""
        meal = {
            "recipe_id": str(sample_recipe.id),
            "date": date.today().isoformat(),
            "meal_type": meal_type,
        }
        for _ in range(2):  # every time, not just the first
            if via == "form":
                authenticated_client.post("/meal-plan/add", data=meal)
            else:
                authenticated_client.post(
                    "/meal-plan/apply-similar-recipes", json={"recipes": [meal]}
                )
            page = authenticated_client.get("/meal-plan").data
            assert (b"data-dinner-planned" in page) is celebrates
            assert b"data-dinner-planned" not in authenticated_client.get("/meal-plan").data

    def test_daily_summary_route_sends_pending_updates(
        self, client, db_session, monkeypatch, sample_household, sample_user
    ):
        """Daily summaries should process unemailed changes in changed_at order."""
        monkeypatch.setenv("CRON_SECRET_TOKEN", "test-cron-token")

        first_change = MealPlanChange(
            household_id=sample_household.id,
            change_type="added",
            meal_name="Pasta Night",
            meal_date=date.today(),
            meal_type="dinner",
            changed_by_user_id=sample_user.id,
            changed_at=datetime(2024, 1, 2, 18, 0, 0),
        )
        second_change = MealPlanChange(
            household_id=sample_household.id,
            change_type="updated",
            meal_name="Taco Tuesday",
            meal_date=date.today(),
            meal_type="lunch",
            changed_by_user_id=sample_user.id,
            changed_at=datetime(2024, 1, 2, 19, 0, 0),
            change_details="Moved to lunch",
        )
        db_session.add_all([first_change, second_change])
        db_session.commit()

        captured = {}

        def fake_send_summary_email(**kwargs):
            captured["recipient_email"] = kwargs["recipient_email"]
            captured["added_names"] = [
                change.meal_name for change in kwargs["added_changes"]
            ]
            captured["updated_names"] = [
                change.meal_name for change in kwargs["updated_changes"]
            ]

        monkeypatch.setattr(
            "routes.meal_plan._send_meal_plan_summary_email", fake_send_summary_email
        )

        response = client.post(
            "/meal-plan/send-daily-summaries",
            headers={"X-Cron-Token": "test-cron-token"},
        )

        assert response.status_code == 200
        payload = response.get_json()
        assert payload["results"][0]["status"] == "success"
        assert payload["results"][0]["emails_sent"] == 1
        assert payload["results"][0]["changes_count"] == 2
        assert captured == {
            "recipient_email": sample_user.email,
            "added_names": ["Pasta Night"],
            "updated_names": ["Taco Tuesday"],
        }

        refreshed_changes = MealPlanChange.query.order_by(
            MealPlanChange.changed_at
        ).all()
        assert [change.emailed for change in refreshed_changes] == [True, True]

    def test_weekly_reminder_requires_cron_token(self, client, monkeypatch):
        """Weekly reminders should reject requests without the cron token."""
        monkeypatch.setenv("CRON_SECRET_TOKEN", "test-cron-token")

        response = client.post("/meal-plan/send-weekly-reminders")

        assert response.status_code == 401

    def test_weekly_reminder_skipped_outside_sunday_evening(
        self, client, monkeypatch, sample_household
    ):
        """Hourly scheduler runs outside Sunday 7pm Eastern should send nothing."""
        monkeypatch.setenv("CRON_SECRET_TOKEN", "test-cron-token")
        # Saturday 7pm
        monkeypatch.setattr(
            "routes.meal_plan.get_est_now", lambda: datetime(2026, 11, 7, 19, 0, 0)
        )
        sent = []
        monkeypatch.setattr(
            "routes.meal_plan._send_weekly_reminder_email",
            lambda **kwargs: sent.append(kwargs),
        )

        response = client.post(
            "/meal-plan/send-weekly-reminders",
            headers={"X-Cron-Token": "test-cron-token"},
        )

        assert response.status_code == 200
        assert response.get_json()["message"] == "Not reminder time, skipped"
        assert sent == []

    def test_weekly_reminder_sends_to_opted_in_members_on_sunday_evening(
        self, client, db_session, monkeypatch, sample_household, sample_user
    ):
        """Sunday 7pm Eastern run should email opted-in members about next week."""
        monkeypatch.setenv("CRON_SECRET_TOKEN", "test-cron-token")
        # Sunday 7:02pm
        monkeypatch.setattr(
            "routes.meal_plan.get_est_now", lambda: datetime(2026, 11, 8, 19, 2, 0)
        )

        opted_out_user = User.signup(
            username="optedout",
            email="optedout@example.com",
            password="password123",
        )
        db_session.flush()
        db_session.add(
            HouseholdMember(
                household_id=sample_household.id,
                user_id=opted_out_user.id,
                role="member",
                receive_weekly_reminder_emails=False,
            )
        )
        db_session.add_all(
            [
                MealPlanEntry(
                    household_id=sample_household.id,
                    custom_meal_name="Next Monday Dinner",
                    date=date(2026, 11, 9),
                    meal_type="dinner",
                ),
                MealPlanEntry(
                    household_id=sample_household.id,
                    custom_meal_name="This Sunday Dinner",
                    date=date(2026, 11, 8),
                    meal_type="dinner",
                ),
            ]
        )
        db_session.commit()

        sent = []
        monkeypatch.setattr(
            "routes.meal_plan._send_weekly_reminder_email",
            lambda **kwargs: sent.append(kwargs),
        )

        response = client.post(
            "/meal-plan/send-weekly-reminders",
            headers={"X-Cron-Token": "test-cron-token"},
        )

        assert response.status_code == 200
        assert response.get_json()["emails_sent"] == 1
        assert [s["recipient_email"] for s in sent] == [sample_user.email]
        assert sent[0]["week_start"] == date(2026, 11, 9)
        assert sent[0]["planned_count"] == 1

    def test_toggle_weekly_reminder_emails(
        self, authenticated_client, db_session, sample_household, sample_user
    ):
        """Users can turn their own weekly reminder emails off."""
        member = HouseholdMember.query.filter_by(
            household_id=sample_household.id, user_id=sample_user.id
        ).first()
        assert member.receive_weekly_reminder_emails is True

        response = authenticated_client.post(
            "/household/toggle-weekly-reminder-emails",
            json={"member_id": member.id, "enabled": False},
        )

        assert response.status_code == 200
        db_session.refresh(member)
        assert member.receive_weekly_reminder_emails is False


@pytest.mark.integration
class TestKrogerRoutes:
    """Tests for Kroger auth recovery and export summary routes."""

    def _add_grocery_list_item(
        self,
        db_session,
        grocery_list,
        ingredient_name,
        quantity=1,
        measurement="unit",
    ):
        """Create a grocery-list item for Kroger route tests."""
        ingredient = RecipeIngredient(
            ingredient_name=ingredient_name,
            quantity=quantity,
            measurement=measurement,
        )
        db_session.add(ingredient)
        db_session.flush()

        grocery_list_item = GroceryListItem(
            grocery_list_id=grocery_list.id,
            recipe_ingredient_id=ingredient.id,
        )
        db_session.add(grocery_list_item)
        db_session.commit()
        return grocery_list_item

    def _add_household_member(
        self, db_session, household, sample_user, username, email
    ):
        """Create a second household member for route tests."""
        household_user = User(
            username=username,
            email=email,
            password=sample_user.password,
        )
        db_session.add(household_user)
        db_session.flush()
        db_session.add(
            HouseholdMember(
                household_id=household.id,
                user_id=household_user.id,
                role="member",
            )
        )
        db_session.commit()
        return household_user

    def test_send_to_cart_with_expired_token_shows_reconnect_prompt(
        self,
        authenticated_client,
        db_session,
        monkeypatch,
        sample_household,
        sample_user,
    ):
        """Expired auth should preserve cart selections and guide the user to reconnect."""
        second_user = self._add_household_member(
            db_session,
            sample_household,
            sample_user,
            "housemate",
            "housemate@example.com",
        )
        sample_user.oauth_token = "expired-token"
        sample_user.refresh_token = "refresh-token"
        sample_household.kroger_user_id = sample_user.id
        db_session.commit()

        workflow = authenticated_client.application.config["kroger_workflow"]
        monkeypatch.setattr(workflow, "ensure_valid_token", lambda user: None)

        with authenticated_client.session_transaction() as sess:
            sess["household_id"] = sample_household.id
            sess["products_for_cart"] = [{"upc": "000111222333", "quantity": 1}]
            sess["skipped_ingredients"] = ["1 unit milk"]
            sess["location_id"] = "store-123"

        response = authenticated_client.get(
            f"/send-to-cart?confirmed=true&email_recipient_ids={second_user.id}&include_grocery_list=true",
            follow_redirects=True,
        )

        assert response.status_code == 200
        assert b"Reconnect Kroger to finish sending your cart" in response.data
        assert b"Reconnect Kroger" in response.data
        assert b"Dismiss" in response.data
        assert (
            b"Your Kroger connection expired before we could send your cart"
            in response.data
        )
        assert (
            b"Your Kroger connection expired before we could send your cart. "
            b"Reconnect to continue." not in response.data
        )

        with authenticated_client.session_transaction() as sess:
            assert sess["products_for_cart"] == [{"upc": "000111222333", "quantity": 1}]
            assert sess["skipped_ingredients"] == ["1 unit milk"]
            assert "confirmed=true" in sess["kroger_post_auth_redirect"]
            assert (
                f"email_recipient_ids={second_user.id}"
                in sess["kroger_post_auth_redirect"]
            )
            assert "include_grocery_list=true" in sess["kroger_post_auth_redirect"]
            assert sess["kroger_recovery_prompt"]["primary_url"].endswith(
                "/authenticate?resume=send-to-cart"
            )

    def test_authenticate_resume_keeps_cart_progress(
        self, authenticated_client, monkeypatch
    ):
        """Reconnect auth should not clear the in-progress Kroger cart state."""
        workflow = authenticated_client.application.config["kroger_workflow"]
        captured = {}

        def fake_handle_authentication(
            user, oauth_base_url, redirect_url, success_redirect_url=None
        ):
            captured["success_redirect_url"] = success_redirect_url
            return success_redirect_url

        monkeypatch.setattr(
            workflow, "handle_authentication", fake_handle_authentication
        )

        with authenticated_client.session_transaction() as sess:
            sess["products_for_cart"] = [{"upc": "000111222333", "quantity": 1}]
            sess["kroger_post_auth_redirect"] = "/send-to-cart?confirmed=true"

        response = authenticated_client.get(
            "/authenticate?resume=send-to-cart", follow_redirects=False
        )

        assert response.status_code == 302
        assert response.headers["Location"].endswith("/send-to-cart?confirmed=true")
        assert captured["success_redirect_url"] == "/send-to-cart?confirmed=true"

        with authenticated_client.session_transaction() as sess:
            assert sess["products_for_cart"] == [{"upc": "000111222333", "quantity": 1}]

    def test_callback_resumes_saved_send_to_cart_after_success(
        self, authenticated_client, monkeypatch
    ):
        """Successful Kroger callback should resume the saved cart flow."""
        workflow = authenticated_client.application.config["kroger_workflow"]
        monkeypatch.setattr(
            workflow,
            "handle_callback",
            lambda authorization_code, user, redirect_url: True,
        )

        with authenticated_client.session_transaction() as sess:
            sess["kroger_post_auth_redirect"] = "/send-to-cart?confirmed=true"
            sess["kroger_recovery_prompt"] = {
                "title": "Reconnect Kroger to finish sending your cart",
                "message": "Reconnect to continue.",
                "primary_label": "Reconnect Kroger",
                "primary_url": "/authenticate?resume=send-to-cart",
            }

        response = authenticated_client.get("/callback?code=test-code")

        assert response.status_code == 302
        assert response.headers["Location"].endswith("/send-to-cart?confirmed=true")

        with authenticated_client.session_transaction() as sess:
            assert "kroger_post_auth_redirect" not in sess
            assert "kroger_recovery_prompt" not in sess

    def test_dismiss_recovery_prompt_clears_kroger_flow_session(
        self, authenticated_client
    ):
        """Dismissing the recovery prompt should clear all in-progress Kroger state."""
        with authenticated_client.session_transaction() as sess:
            sess["products_for_cart"] = [{"upc": "000111222333", "quantity": 1}]
            sess["items_to_choose_from"] = [{"id": "000111222333"}]
            sess["location_id"] = "store-123"
            sess["stores"] = [("123 Main St", "Cincinnati", "store-123")]
            sess["ingredient_details"] = [{"name": "milk"}]
            sess["current_ingredient_detail"] = {"name": "milk"}
            sess["skipped_ingredients"] = ["1 unit milk"]
            sess["skipped_grocery_list_item_ids"] = [42]
            sess["kroger_post_auth_redirect"] = "/send-to-cart?confirmed=true"
            sess["kroger_recovery_prompt"] = {
                "title": "We couldn't send your cart to Kroger",
                "message": "Your selections are still saved.",
                "primary_label": "Try Again",
                "primary_url": "/send-to-cart?confirmed=true",
            }
            sess["show_modal"] = True

        response = authenticated_client.post(
            "/dismiss-recovery-prompt", follow_redirects=False
        )

        assert response.status_code == 302
        assert response.headers["Location"].endswith("/")

        with authenticated_client.session_transaction() as sess:
            assert "products_for_cart" not in sess
            assert "items_to_choose_from" not in sess
            assert "location_id" not in sess
            assert "stores" not in sess
            assert "ingredient_details" not in sess
            assert "current_ingredient_detail" not in sess
            assert "skipped_ingredients" not in sess
            assert "skipped_grocery_list_item_ids" not in sess
            assert "kroger_post_auth_redirect" not in sess
            assert "kroger_recovery_prompt" not in sess
            assert sess["show_modal"] is False

    def test_send_to_cart_shows_summary_even_without_skipped_items(
        self,
        authenticated_client,
        db_session,
        sample_household,
        sample_user,
        sample_grocery_list,
    ):
        """The export summary should still appear when nothing was skipped."""
        second_user = self._add_household_member(
            db_session,
            sample_household,
            sample_user,
            "housemate",
            "housemate@example.com",
        )

        with authenticated_client.session_transaction() as sess:
            sess["household_id"] = sample_household.id
            sess["products_for_cart"] = [{"upc": "000111222333", "quantity": 1}]

        response = authenticated_client.get("/send-to-cart", follow_redirects=True)

        assert response.status_code == 200
        assert b"Kroger Export Summary" in response.data
        assert b"Continue to Kroger" in response.data
        assert b"Remove exported pantry list items after sending" in response.data
        assert b"Email selected household members" in response.data
        assert second_user.username.encode() in response.data
        assert second_user.email.encode() in response.data
        assert b"Include the pantry list in the email" in response.data

    def test_send_to_cart_emails_household_members_when_requested(
        self,
        authenticated_client,
        db_session,
        monkeypatch,
        sample_household,
        sample_user,
        sample_grocery_list,
    ):
        """Requesting household email notifications should trigger the Kroger email helper."""
        second_user = self._add_household_member(
            db_session,
            sample_household,
            sample_user,
            "familymember",
            "familymember@example.com",
        )
        self._add_grocery_list_item(db_session, sample_grocery_list, "milk")
        self._add_grocery_list_item(db_session, sample_grocery_list, "bread")

        sample_user.oauth_token = "valid-token"
        sample_user.refresh_token = "refresh-token"
        sample_household.kroger_user_id = sample_user.id
        db_session.commit()

        workflow = authenticated_client.application.config["kroger_workflow"]
        monkeypatch.setattr(workflow, "ensure_valid_token", lambda user: "valid-token")
        monkeypatch.setattr(workflow, "handle_send_to_cart", lambda token: True)

        captured = {}

        def fake_send_household_email(
            recipient_ids,
            removed_exported_items,
            include_grocery_list,
            grocery_list_items,
            skipped_items,
        ):
            captured["recipient_ids"] = recipient_ids
            captured["removed_exported_items"] = removed_exported_items
            captured["include_grocery_list"] = include_grocery_list
            captured["grocery_list_items"] = grocery_list_items
            captured["skipped_items"] = skipped_items
            return 1

        monkeypatch.setattr(
            "routes.kroger._send_household_kroger_order_created_emails",
            fake_send_household_email,
        )

        with authenticated_client.session_transaction() as sess:
            sess["household_id"] = sample_household.id
            sess["products_for_cart"] = [{"upc": "000111222333", "quantity": 1}]
            sess["skipped_ingredients"] = ["1 unit eggs", "2 cups spinach"]

        response = authenticated_client.get(
            f"/send-to-cart?confirmed=true&email_recipient_ids={second_user.id}&include_grocery_list=true",
            follow_redirects=False,
        )

        assert response.status_code == 302
        assert response.headers["Location"].endswith("/")
        with authenticated_client.session_transaction() as sess:
            assert sess["open_modal"] == "modal-kroger-sent"
            assert sess["kroger_last_send"]["count"] == 1
        assert captured == {
            "recipient_ids": [second_user.id],
            "removed_exported_items": False,
            "include_grocery_list": True,
            "grocery_list_items": ["1 unit milk", "1 unit bread"],
            "skipped_items": ["1 unit eggs", "2 cups spinach"],
        }

    def test_send_to_cart_remove_added_keeps_skipped_items(
        self,
        authenticated_client,
        db_session,
        monkeypatch,
        sample_household,
        sample_user,
        sample_grocery_list,
    ):
        """Removing exported items should leave skipped grocery-list items in place."""
        milk_item = self._add_grocery_list_item(db_session, sample_grocery_list, "milk")
        self._add_grocery_list_item(db_session, sample_grocery_list, "bread")

        sample_user.oauth_token = "valid-token"
        sample_user.refresh_token = "refresh-token"
        sample_household.kroger_user_id = sample_user.id
        db_session.commit()

        workflow = authenticated_client.application.config["kroger_workflow"]
        monkeypatch.setattr(workflow, "ensure_valid_token", lambda user: "valid-token")
        monkeypatch.setattr(workflow, "handle_send_to_cart", lambda token: True)

        with authenticated_client.session_transaction() as sess:
            sess["household_id"] = sample_household.id
            sess["products_for_cart"] = [{"upc": "000111222333", "quantity": 1}]
            sess["selected_recipe_ids"] = ["recipe-1"]
            sess["skipped_ingredients"] = ["1 unit milk"]
            sess["skipped_grocery_list_item_ids"] = [milk_item.id]

        response = authenticated_client.get(
            "/send-to-cart?confirmed=true&remove_added=true", follow_redirects=False
        )

        assert response.status_code == 302
        assert response.headers["Location"].endswith("/")
        with authenticated_client.session_transaction() as sess:
            assert sess["open_modal"] == "modal-kroger-sent"
            assert sess["kroger_last_send"]["count"] == 1

        remaining_items = GroceryListItem.query.filter_by(
            grocery_list_id=sample_grocery_list.id
        ).all()
        assert [item.recipe_ingredient.ingredient_name for item in remaining_items] == [
            "milk"
        ]

        with authenticated_client.session_transaction() as sess:
            assert "selected_recipe_ids" not in sess
            assert "skipped_ingredients" not in sess
            assert "skipped_grocery_list_item_ids" not in sess

    def test_send_to_cart_remove_added_clears_list_when_nothing_skipped(
        self,
        authenticated_client,
        db_session,
        monkeypatch,
        sample_household,
        sample_user,
        sample_grocery_list,
    ):
        """Removing exported items with no skipped items should clear the pantry list."""
        self._add_grocery_list_item(db_session, sample_grocery_list, "milk")
        self._add_grocery_list_item(db_session, sample_grocery_list, "bread")

        sample_user.oauth_token = "valid-token"
        sample_user.refresh_token = "refresh-token"
        sample_household.kroger_user_id = sample_user.id
        db_session.commit()

        workflow = authenticated_client.application.config["kroger_workflow"]
        monkeypatch.setattr(workflow, "ensure_valid_token", lambda user: "valid-token")
        monkeypatch.setattr(workflow, "handle_send_to_cart", lambda token: True)

        with authenticated_client.session_transaction() as sess:
            sess["household_id"] = sample_household.id
            sess["products_for_cart"] = [{"upc": "000111222333", "quantity": 1}]
            sess["selected_recipe_ids"] = ["recipe-1"]

        response = authenticated_client.get(
            "/send-to-cart?confirmed=true&remove_added=true", follow_redirects=False
        )

        assert response.status_code == 302
        assert response.headers["Location"].endswith("/")
        with authenticated_client.session_transaction() as sess:
            assert sess["open_modal"] == "modal-kroger-sent"
            assert sess["kroger_last_send"]["count"] == 1
        assert (
            GroceryListItem.query.filter_by(
                grocery_list_id=sample_grocery_list.id
            ).count()
            == 0
        )

        with authenticated_client.session_transaction() as sess:
            assert "selected_recipe_ids" not in sess

    def test_send_to_cart_continue_keeps_grocery_list_intact(
        self,
        authenticated_client,
        db_session,
        monkeypatch,
        sample_household,
        sample_user,
        sample_grocery_list,
    ):
        """The standard continue path should not change the pantry list."""
        milk_item = self._add_grocery_list_item(db_session, sample_grocery_list, "milk")
        self._add_grocery_list_item(db_session, sample_grocery_list, "bread")

        sample_user.oauth_token = "valid-token"
        sample_user.refresh_token = "refresh-token"
        sample_household.kroger_user_id = sample_user.id
        db_session.commit()

        workflow = authenticated_client.application.config["kroger_workflow"]
        monkeypatch.setattr(workflow, "ensure_valid_token", lambda user: "valid-token")
        monkeypatch.setattr(workflow, "handle_send_to_cart", lambda token: True)

        with authenticated_client.session_transaction() as sess:
            sess["household_id"] = sample_household.id
            sess["products_for_cart"] = [{"upc": "000111222333", "quantity": 1}]
            sess["items_to_choose_from"] = [{"id": "000111222333"}]
            sess["location_id"] = "store-123"
            sess["ingredient_details"] = [{"name": "milk"}]
            sess["current_ingredient_detail"] = {"name": "milk"}
            sess["skipped_ingredients"] = ["1 unit milk"]
            sess["skipped_grocery_list_item_ids"] = [milk_item.id]
            sess["kroger_post_auth_redirect"] = "/send-to-cart?confirmed=true"
            sess["kroger_recovery_prompt"] = {
                "title": "We couldn't send your cart to Kroger",
                "message": "Your selections are still saved.",
                "primary_label": "Try Again",
                "primary_url": "/send-to-cart?confirmed=true",
            }

        response = authenticated_client.get(
            "/send-to-cart?confirmed=true", follow_redirects=False
        )

        assert response.status_code == 302
        assert response.headers["Location"].endswith("/")
        with authenticated_client.session_transaction() as sess:
            assert sess["open_modal"] == "modal-kroger-sent"
            assert sess["kroger_last_send"]["count"] == 1

        remaining_items = GroceryListItem.query.filter_by(
            grocery_list_id=sample_grocery_list.id
        ).all()
        assert [item.recipe_ingredient.ingredient_name for item in remaining_items] == [
            "milk",
            "bread",
        ]

        with authenticated_client.session_transaction() as sess:
            assert "products_for_cart" not in sess
            assert "items_to_choose_from" not in sess
            assert "location_id" not in sess
            assert "ingredient_details" not in sess
            assert "current_ingredient_detail" not in sess
            assert "skipped_ingredients" not in sess
            assert "skipped_grocery_list_item_ids" not in sess
            assert "kroger_post_auth_redirect" not in sess
            assert "kroger_recovery_prompt" not in sess
    # --- ZIP code / store lookup -------------------------------------------

    def _household_account_expired(self, db_session, sample_household, sample_user):
        """Household Kroger account belongs to another member and its token is dead;
        the logged-in member has their own working connection."""
        owner = self._add_household_member(
            db_session, sample_household, sample_user, "kroger_owner", "owner@example.com"
        )
        owner.oauth_token = "expired-household-token"
        owner.refresh_token = "dead-refresh"
        sample_user.oauth_token = "member-token"
        sample_user.refresh_token = "member-refresh"
        sample_household.kroger_user_id = owner.id
        db_session.commit()
        return owner

    def test_location_search_falls_back_to_member_account(
        self, authenticated_client, db_session, sample_household, sample_user, monkeypatch
    ):
        """An expired household Kroger account must not loop back to the ZIP modal."""
        owner = self._household_account_expired(db_session, sample_household, sample_user)
        workflow = authenticated_client.application.config["kroger_workflow"]
        monkeypatch.setattr(
            workflow,
            "ensure_valid_token",
            lambda user: None if user.id == owner.id else "member-token",
        )
        calls = {}

        def fake_get_stores(zipcode, token, limit=5):
            calls["zipcode"], calls["token"] = zipcode, token
            return [("1 Main St", "Lexington", "loc-1")]

        monkeypatch.setattr(workflow.kroger_service, "get_stores", fake_get_stores)
        with authenticated_client.session_transaction() as sess:
            sess["household_id"] = sample_household.id

        response = authenticated_client.post("/location-search", data={"zipcode": " 40391-1234 "})

        assert response.status_code == 302
        assert calls == {"zipcode": "40391", "token": "member-token"}
        with authenticated_client.session_transaction() as sess:
            assert sess["open_modal"] == "modal-store"
            assert sess["stores"] == [["1 Main St", "Lexington", "loc-1"]] or sess["stores"] == [("1 Main St", "Lexington", "loc-1")]
            assert sess["kroger_flow_user_id"] == sample_user.id

    def test_location_search_rejects_invalid_zip(
        self, authenticated_client, sample_household, monkeypatch
    ):
        """A malformed ZIP explains itself instead of silently reopening the modal."""
        workflow = authenticated_client.application.config["kroger_workflow"]
        monkeypatch.setattr(
            workflow.kroger_service,
            "get_stores",
            lambda *a, **k: pytest.fail("Kroger should not be called for a bad ZIP"),
        )
        with authenticated_client.session_transaction() as sess:
            sess["household_id"] = sample_household.id

        response = authenticated_client.post(
            "/location-search", data={"zipcode": "abc"}, follow_redirects=True
        )

        assert response.status_code == 200
        assert b"Enter a 5-digit ZIP code." in response.data

    def test_location_search_explains_no_nearby_stores(
        self, authenticated_client, db_session, sample_household, sample_user, monkeypatch
    ):
        """No stores near the ZIP shows a message and keeps what was typed."""
        sample_user.oauth_token = "member-token"
        sample_user.refresh_token = "member-refresh"
        sample_household.kroger_user_id = sample_user.id
        db_session.commit()
        workflow = authenticated_client.application.config["kroger_workflow"]
        monkeypatch.setattr(workflow, "ensure_valid_token", lambda user: "member-token")
        monkeypatch.setattr(workflow.kroger_service, "get_stores", lambda *a, **k: [])
        with authenticated_client.session_transaction() as sess:
            sess["household_id"] = sample_household.id

        response = authenticated_client.post(
            "/location-search", data={"zipcode": "99999"}, follow_redirects=True
        )

        assert b"No Kroger stores found near 99999" in response.data
        assert b'value="99999"' in response.data

    def test_location_search_prompts_reconnect_when_no_account_works(
        self, authenticated_client, db_session, sample_household, sample_user, monkeypatch
    ):
        """When every Kroger connection is dead, ask to reconnect instead of looping."""
        self._household_account_expired(db_session, sample_household, sample_user)
        workflow = authenticated_client.application.config["kroger_workflow"]
        monkeypatch.setattr(workflow, "ensure_valid_token", lambda user: None)
        with authenticated_client.session_transaction() as sess:
            sess["household_id"] = sample_household.id

        response = authenticated_client.post(
            "/location-search", data={"zipcode": "40391"}, follow_redirects=True
        )

        assert b"Reconnect Kroger to pick a store" in response.data

    def test_authenticate_uses_working_household_account(
        self, authenticated_client, db_session, sample_household, sample_user, monkeypatch
    ):
        """A member skips Kroger login when the household account still works."""
        owner = self._add_household_member(
            db_session, sample_household, sample_user, "kroger_owner2", "owner2@example.com"
        )
        owner.oauth_token = "household-token"
        owner.refresh_token = "household-refresh"
        sample_household.kroger_user_id = owner.id
        db_session.commit()
        workflow = authenticated_client.application.config["kroger_workflow"]
        monkeypatch.setattr(workflow, "ensure_valid_token", lambda user: "household-token")
        monkeypatch.setattr(
            workflow,
            "handle_authentication",
            lambda *a, **k: pytest.fail("member should not be sent to Kroger login"),
        )
        with authenticated_client.session_transaction() as sess:
            sess["household_id"] = sample_household.id

        response = authenticated_client.get("/authenticate")

        assert response.status_code == 302
        with authenticated_client.session_transaction() as sess:
            assert sess["open_modal"] == "modal-zipcode"
            assert sess["kroger_flow_user_id"] == owner.id


    # --- Send-to-cart: account choice, confirmation, empty carts, retries ---

    def _two_kroger_accounts(self, db_session, sample_household, sample_user):
        """Household account belongs to another member; the sender has their own too."""
        owner = self._add_household_member(
            db_session, sample_household, sample_user, "kroger_owner3", "owner3@example.com"
        )
        owner.oauth_token, owner.refresh_token = "household-token", "household-refresh"
        sample_user.oauth_token, sample_user.refresh_token = "member-token", "member-refresh"
        sample_household.kroger_user_id = owner.id
        db_session.commit()
        return owner

    def _send(self, client, sample_household, query, monkeypatch, tokens):
        workflow = client.application.config["kroger_workflow"]
        monkeypatch.setattr(workflow, "ensure_valid_token", lambda user: tokens.get(user.id))
        sent = {}

        def fake_send(token):
            sent["token"] = token
            return True

        monkeypatch.setattr(workflow, "handle_send_to_cart", fake_send)
        with client.session_transaction() as sess:
            sess["household_id"] = sample_household.id
            sess["products_for_cart"] = [{"upc": "000111222333", "quantity": 2}]
            sess["location_id"] = "loc-1"
            sess["stores"] = [["1 Main St", "Lexington", "loc-1"]]
        response = client.get(f"/send-to-cart?confirmed=true{query}", follow_redirects=False)
        return response, sent

    def test_send_to_cart_defaults_to_household_account(
        self, authenticated_client, db_session, sample_household, sample_user, monkeypatch
    ):
        owner = self._two_kroger_accounts(db_session, sample_household, sample_user)
        response, sent = self._send(
            authenticated_client, sample_household, "", monkeypatch,
            {owner.id: "household-token", sample_user.id: "member-token"},
        )

        assert response.headers["Location"].endswith("/")
        assert sent["token"] == "household-token"
        with authenticated_client.session_transaction() as sess:
            assert sess["open_modal"] == "modal-kroger-sent"
            assert sess["kroger_last_send"] == {
                "count": 2,
                "account_label": "kroger_owner3's Kroger account",
                "account_owner": "kroger_owner3",
                "is_self": False,
                "store": "1 Main St, Lexington",
                "repeat": False,
            }

        page = authenticated_client.get("/?direct=1")
        assert b"Sent to Kroger" in page.data
        assert b"kroger_owner3&#39;s Kroger account" in page.data
        assert b"If Kroger asks for a store, choose 1 Main St, Lexington" in page.data

    def test_send_to_cart_can_use_senders_own_account(
        self, authenticated_client, db_session, sample_household, sample_user, monkeypatch
    ):
        owner = self._two_kroger_accounts(db_session, sample_household, sample_user)
        response, sent = self._send(
            authenticated_client, sample_household, "&kroger_account=me", monkeypatch,
            {owner.id: "household-token", sample_user.id: "member-token"},
        )

        assert sent["token"] == "member-token"
        with authenticated_client.session_transaction() as sess:
            assert sess["kroger_last_send"]["account_label"] == "your Kroger account"
            assert sess["kroger_last_send"]["is_self"] is True

    def test_confirm_step_offers_account_choice(
        self, authenticated_client, db_session, sample_household, sample_user
    ):
        self._two_kroger_accounts(db_session, sample_household, sample_user)
        with authenticated_client.session_transaction() as sess:
            sess["household_id"] = sample_household.id
            sess["products_for_cart"] = [{"upc": "000111222333", "quantity": 1}]

        response = authenticated_client.get("/send-to-cart", follow_redirects=True)

        assert b'name="kroger_account" value="household" checked' in response.data
        assert b'name="kroger_account" value="me"' in response.data
        assert b"kroger_owner3&#39;s Kroger account" in response.data

    def test_expired_household_account_offers_senders_own_account(
        self, authenticated_client, db_session, sample_household, sample_user, monkeypatch
    ):
        owner = self._two_kroger_accounts(db_session, sample_household, sample_user)
        response, sent = self._send(
            authenticated_client, sample_household, "", monkeypatch,
            {owner.id: None, sample_user.id: "member-token"},
        )

        assert sent == {}
        with authenticated_client.session_transaction() as sess:
            prompt = sess["kroger_recovery_prompt"]
            assert prompt["title"] == "kroger_owner3's Kroger connection has expired"
            assert prompt["primary_label"] == "Send to my Kroger account"
            assert "kroger_account=me" in sess["kroger_post_auth_redirect"]
            assert sess["products_for_cart"]  # picks kept

    def test_send_after_already_sent_shows_confirmation_not_error(
        self, authenticated_client, sample_household, monkeypatch
    ):
        """Back-button resubmits must not send an empty cart to Kroger."""
        workflow = authenticated_client.application.config["kroger_workflow"]
        monkeypatch.setattr(
            workflow, "handle_send_to_cart",
            lambda token: pytest.fail("an empty cart must not be sent to Kroger"),
        )
        with authenticated_client.session_transaction() as sess:
            sess["household_id"] = sample_household.id
            sess["kroger_last_send"] = {
                "count": 2, "account_label": "your Kroger account", "account_owner": "testuser",
                "is_self": True, "store": None, "repeat": False,
            }
            sess["kroger_recovery_prompt"] = {"title": "We couldn't send your cart to Kroger"}

        response = authenticated_client.get("/send-to-cart?confirmed=true", follow_redirects=True)

        assert b"Already sent to Kroger" in response.data
        assert b"We couldn&#39;t send your cart to Kroger" not in response.data

    def test_send_with_nothing_picked_explains_instead_of_failing(
        self, authenticated_client, sample_household, monkeypatch
    ):
        workflow = authenticated_client.application.config["kroger_workflow"]
        monkeypatch.setattr(
            workflow, "handle_send_to_cart",
            lambda token: pytest.fail("an empty cart must not be sent to Kroger"),
        )
        with authenticated_client.session_transaction() as sess:
            sess["household_id"] = sample_household.id

        response = authenticated_client.get("/send-to-cart?confirmed=true", follow_redirects=True)

        assert b"No products were picked" in response.data

    def test_add_items_to_cart_retries_kroger_server_errors(self, authenticated_client, monkeypatch):
        from kroger import KrogerAPIService
        import kroger as kroger_module

        statuses = iter([500, 502, 204])
        calls = []

        class FakeResponse:
            def __init__(self, status):
                self.status_code, self.text = status, ""

        def fake_put(*args, **kwargs):
            calls.append(1)
            return FakeResponse(next(statuses))

        monkeypatch.setattr(kroger_module.requests, "put", fake_put)
        monkeypatch.setattr(kroger_module.time, "sleep", lambda s: None)
        service = KrogerAPIService("id", "secret")

        with authenticated_client.application.test_request_context():
            assert service.add_items_to_cart([{"upc": "1", "quantity": 1}], "tok") is True
        assert len(calls) == 3

    def test_add_items_to_cart_does_not_retry_read_timeout(self, authenticated_client, monkeypatch):
        """A timed-out add may have gone through; retrying could double quantities."""
        from kroger import KrogerAPIService
        import kroger as kroger_module

        calls = []

        def fake_put(*args, **kwargs):
            calls.append(1)
            raise kroger_module.requests.exceptions.ReadTimeout("slow")

        monkeypatch.setattr(kroger_module.requests, "put", fake_put)
        monkeypatch.setattr(kroger_module.time, "sleep", lambda s: None)
        service = KrogerAPIService("id", "secret")

        with authenticated_client.application.test_request_context():
            assert service.add_items_to_cart([{"upc": "1", "quantity": 1}], "tok") is False
        assert len(calls) == 1

@pytest.mark.integration
class TestAdminSetup:
    def test_no_public_way_to_become_admin(self, client, db_session, sample_user):
        """This page once made any account an admin without a login."""
        assert client.get("/admin/setup-admin").status_code == 404
        response = client.post("/admin/setup-admin", data={"email": sample_user.email})
        assert response.status_code == 404
        db_session.refresh(sample_user)
        assert not sample_user.is_admin


class TestUtilityRoutes:
    """Tests for utility routes and error handlers."""

    def test_404_handler(self, client):
        """Test that 404 errors are handled gracefully."""
        response = client.get("/nonexistent-page-12345")
        assert response.status_code == 404
        assert b"every aisle" in response.data

    def test_404_page_when_logged_in(self, authenticated_client, sample_household):
        """The page also renders with the full signed-in navigation."""
        response = authenticated_client.get("/nonexistent-page-12345")
        assert response.status_code == 404
        assert b"every aisle" in response.data
        assert b"tabbar" in response.data

    def test_health_check(self, client):
        """Test basic application health."""
        # Try accessing a public endpoint
        response = client.get('/login')
        assert response.status_code == 200


@pytest.mark.integration
class TestCheckRecipe:
    """Tests for re-checking a saved recipe against its source page."""

    def _setup(self, monkeypatch, scraped, sample_recipe, db_session, stored_lines):
        from models import RecipeIngredient

        for qty, unit, name in stored_lines:
            sample_recipe.recipe_ingredients.append(
                RecipeIngredient(quantity=qty, measurement=unit, ingredient_name=name)
            )
        db_session.commit()

        monkeypatch.setattr("routes.recipes.scrape_recipe_data", lambda url: scraped)
        monkeypatch.setattr("models.Recipe.clean_ingredients_with_ai", classmethod(lambda cls, t: t))

        def fake_parse(cls, text, allow_fallback=True):
            rows = []
            for line in text.splitlines():
                qty, unit, name = line.split(" ", 2)
                rows.append({"quantity": qty, "measurement": unit, "ingredient_name": name})
            return rows

        monkeypatch.setattr("models.Recipe.parse_ingredients", classmethod(fake_parse))

    def test_reports_ingredient_differences(
        self, authenticated_client, sample_recipe, db_session, monkeypatch
    ):
        scraped = {
            "name": "Test Recipe",
            "ingredients": ["2 cup flour", "1 tsp salt"],
            "instructions": "Test recipe notes",
            "error": None,
        }
        self._setup(monkeypatch, scraped, sample_recipe, db_session,
                    [(2, "cup", "flour"), (1, "unit", "2 eggs")])

        response = authenticated_client.post(f"/recipe/{sample_recipe.id}/check")
        body = response.get_json()

        assert response.status_code == 200
        assert body["changed"] == {"name": False, "ingredients_text": True, "notes": False}
        assert body["ingredients_missing"] == ["1 tsp salt"]
        assert body["ingredients_extra"] == ["1 unit 2 eggs"]
        assert body["data"]["ingredients_text"] == "2 cup flour\n1 tsp salt"

    def test_matching_recipe_reports_no_changes(
        self, authenticated_client, sample_recipe, db_session, monkeypatch
    ):
        scraped = {
            "name": "test recipe",
            "ingredients": ["2 cup flour"],
            "instructions": "Test  recipe notes",
            "error": None,
        }
        self._setup(monkeypatch, scraped, sample_recipe, db_session, [(2, "cup", "flour")])

        body = authenticated_client.post(f"/recipe/{sample_recipe.id}/check").get_json()
        assert not any(body["changed"].values())

    def test_does_not_save_anything(
        self, authenticated_client, sample_recipe, db_session, monkeypatch
    ):
        scraped = {"name": "New Name", "ingredients": ["1 tsp salt"], "instructions": "New", "error": None}
        self._setup(monkeypatch, scraped, sample_recipe, db_session, [(2, "cup", "flour")])

        authenticated_client.post(f"/recipe/{sample_recipe.id}/check")
        db_session.refresh(sample_recipe)
        assert sample_recipe.name == "Test Recipe"
        assert [i.ingredient_name for i in sample_recipe.recipe_ingredients] == ["flour"]

    def test_scrape_error_is_returned(
        self, authenticated_client, sample_recipe, db_session, monkeypatch
    ):
        scraped = {"name": "", "ingredients": [], "instructions": "", "error": "Recipe page not found."}
        self._setup(monkeypatch, scraped, sample_recipe, db_session, [])

        response = authenticated_client.post(f"/recipe/{sample_recipe.id}/check")
        assert response.status_code == 400
        assert "not found" in response.get_json()["error"]

    def test_rejects_recipe_from_another_household(
        self, authenticated_client, db_session, monkeypatch
    ):
        from models import Household, Recipe, User

        other_user = User(username="other", email="other@example.com", password="x")
        other_household = Household(name="Other")
        db_session.add_all([other_user, other_household])
        db_session.commit()
        recipe = Recipe(user_id=other_user.id, household_id=other_household.id,
                        name="Secret", url="https://example.com/r")
        db_session.add(recipe)
        db_session.commit()

        monkeypatch.setattr("routes.recipes.scrape_recipe_data",
                            lambda url: pytest.fail("should not scrape"))
        response = authenticated_client.post(f"/recipe/{recipe.id}/check")
        assert response.status_code == 403
