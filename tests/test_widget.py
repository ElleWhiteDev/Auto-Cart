"""Tests for the Android home screen widget."""

from datetime import timedelta

import pytest

from models import Household, HouseholdMember, MealPlanEntry, WidgetConnection
from routes.widget import new_widget_code
from utils import get_est_date

pytestmark = pytest.mark.integration


def _get(client, code):
    return client.get("/api/widget", headers={"Authorization": f"Bearer {code}"})


@pytest.fixture
def code(sample_user, sample_household):
    return new_widget_code(sample_household.id, sample_user.id)


def test_needs_a_working_code(authenticated_client, sample_household):
    assert authenticated_client.get("/api/widget").status_code == 401
    assert _get(authenticated_client, "nope").status_code == 401


def test_shows_seven_days_of_dinners(client, code, db_session, sample_household):
    today = get_est_date()
    for offset, name, kind in ((-1, "Old", "dinner"), (0, "Tacos", "dinner"), (0, "Toast", "breakfast"),
                               (2, "Soup", "dinner"), (2, "Bread", None), (6, "Pizza", "dinner"),
                               (7, "Later", "dinner")):
        db_session.add(MealPlanEntry(household_id=sample_household.id, custom_meal_name=name,
                                     date=today + timedelta(days=offset), meal_type=kind))
    other = Household(name="Neighbors")
    db_session.add(other)
    db_session.flush()
    db_session.add(MealPlanEntry(household_id=other.id, custom_meal_name="Theirs",
                                 date=today, meal_type="dinner"))
    db_session.commit()
    lines = _get(client, code).text.split("\n")
    days = [(today + timedelta(days=i)).strftime("%a") for i in range(7)]
    assert lines[:7] == ["Today: Tacos", f"{days[1]}: –", f"{days[2]}: Soup + Bread", f"{days[3]}: –",
                         f"{days[4]}: –", f"{days[5]}: –", f"{days[6]}: Pizza"]
    assert len(lines) == 8 and lines[7].startswith("Updated ")


def test_setup_file_replace_and_disconnect(authenticated_client, db_session, sample_household):
    HouseholdMember.query.one().role = "member"  # not only for owners
    db_session.commit()

    def download():
        page = authenticated_client.post("/household/widget/connect")
        assert page.headers["Cache-Control"] == "no-store"
        assert "attachment" in page.headers["Content-Disposition"]
        return page.get_json()

    def token(setup):
        return setup["categories"][0]["shortcuts"][0]["authToken"]

    first, second = download(), download()
    refresh, tap = second["categories"][0]["shortcuts"]
    assert refresh["url"].endswith("/api/widget")
    assert refresh["id"] in tap["codeOnPrepare"]
    assert second["variables"][0]["key"] in refresh["codeOnSuccess"]
    assert first["variables"] == second["variables"]  # importing again updates
    assert _get(authenticated_client, token(first)).status_code == 401
    assert _get(authenticated_client, token(second)).status_code == 200
    assert b"Android widget" in authenticated_client.get("/household/settings").data
    authenticated_client.post("/household/widget/disconnect")
    assert WidgetConnection.query.count() == 0
    assert _get(authenticated_client, token(second)).status_code == 401


def test_code_stops_when_its_person_leaves(client, code, db_session):
    db_session.delete(HouseholdMember.query.one())
    db_session.commit()
    assert _get(client, code).status_code == 401


def test_code_cannot_use_homestead(client, code):
    headers = {"Authorization": f"Bearer {code}"}
    assert client.get("/api/homestead/state", headers=headers).status_code == 401
