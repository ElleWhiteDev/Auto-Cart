"""Where a household's items sit in its Kroger store.

Aisles come from two places: the exact product someone picked in Send to
Kroger, or, for everything else, a product search for the ingredient's name.
Both are saved so shopping mode doesn't ask Kroger again on every page load.
"""

import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Dict, List, Optional, Tuple

from sqlalchemy.exc import IntegrityError

from extensions import db
from kroger import KrogerAPIService, get_product_aisle
from logging_config import logger
from models import GroceryListItem, Household, KrogerAisle
from utils import get_est_now

# Stores move things around, so look an aisle up again after this long
AISLE_MAX_AGE = timedelta(days=60)

# Items looked up per request, all at once, so a request ends well inside
# gunicorn's 30s worker timeout
AISLE_BATCH_SIZE = 6


def _key(ingredient_name: str) -> str:
    return ingredient_name.strip().lower()


def get_saved_aisles(household: Optional[Household]) -> Dict[str, KrogerAisle]:
    """Saved aisles at the household's store, by lowercase ingredient name."""
    if not household or not household.kroger_location_id:
        return {}
    rows = KrogerAisle.query.filter(
        KrogerAisle.household_id == household.id,
        KrogerAisle.location_id == household.kroger_location_id,
        KrogerAisle.updated_at > get_est_now() - AISLE_MAX_AGE,
    ).all()
    return {row.ingredient_name: row for row in rows}


# Departments that sit side by side at each end of the store
FIRST_DEPARTMENTS = ("produce", "bakery")
LAST_DEPARTMENTS = ("meat", "dairy")


def _walking_order(aisle: str) -> Tuple:
    """Sort produce and bakery first, then numbered aisles, then other
    departments, with meat and dairy last."""
    name = aisle.lower()
    for section, departments in ((0, FIRST_DEPARTMENTS), (3, LAST_DEPARTMENTS)):
        for position, department in enumerate(departments):
            if department in name:
                return (section, position, name)
    number = re.search(r"\d+", name)
    if number:
        return (1, int(number.group()), name)
    return (2, 0, name)


def group_by_aisle(
    items: List[GroceryListItem], saved: Dict[str, KrogerAisle]
) -> List[Tuple[str, List[GroceryListItem]]]:
    """Split items into (aisle, items) groups, with items that have no aisle last."""
    groups: Dict[str, Tuple[str, List[GroceryListItem]]] = {}
    for item in sorted(items, key=lambda i: _key(i.recipe_ingredient.ingredient_name)):
        row = saved.get(_key(item.recipe_ingredient.ingredient_name))
        aisle = row.aisle.strip() if row else ""
        groups.setdefault(aisle.lower(), (aisle, []))[1].append(item)
    return sorted(groups.values(), key=lambda g: (not g[0], _walking_order(g[0])))


def _save_aisles(
    household: Household, location_id: str, aisles: Dict[str, str], picked: bool
) -> None:
    """Add or replace saved aisles, keyed by lowercase ingredient name."""
    existing = {
        row.ingredient_name: row
        for row in KrogerAisle.query.filter(
            KrogerAisle.household_id == household.id,
            KrogerAisle.location_id == location_id,
            KrogerAisle.ingredient_name.in_(aisles),
        )
    }
    for name, aisle in aisles.items():
        row = existing.get(name)
        if not row:
            row = KrogerAisle(
                household_id=household.id, location_id=location_id, ingredient_name=name
            )
            db.session.add(row)
        row.aisle = aisle
        row.picked = picked
        row.updated_at = get_est_now()
    try:
        db.session.commit()
    except IntegrityError:
        # Another phone in the household saved the same item first
        db.session.rollback()


def save_picked_aisle(
    household: Optional[Household],
    location_id: Optional[str],
    ingredient_name: Optional[str],
    products: List[Dict],
) -> None:
    """Remember the aisle of the product picked for an ingredient."""
    aisle = next((p["aisle"] for p in products if p.get("aisle")), None)
    if household and location_id and ingredient_name and aisle:
        _save_aisles(household, location_id, {_key(ingredient_name): aisle}, picked=True)


def _search_aisle(
    kroger_service: KrogerAPIService, name: str, location_id: str, token: str
) -> Optional[str]:
    """The aisle most of the matching products share, "" if Kroger lists none,
    or None if the search failed."""
    response = kroger_service.search_products(name, location_id, token)
    if response is None:
        return None
    aisles = Counter(
        aisle for aisle in map(get_product_aisle, response.get("data") or []) if aisle
    )
    # Ties go to the better match: Counter keeps first-seen order
    return aisles.most_common(1)[0][0] if aisles else ""


def look_up_aisles(
    kroger_service: KrogerAPIService, household: Household, ingredient_names: List[str]
) -> Dict[str, KrogerAisle]:
    """Ask Kroger for any aisles not saved yet, then return all saved aisles."""
    saved = get_saved_aisles(household)
    location_id = household.kroger_location_id
    missing = sorted({_key(name) for name in ingredient_names} - saved.keys() - {""})
    if not location_id or not missing:
        return saved

    token = kroger_service.get_app_token()
    if not token:
        return saved

    with ThreadPoolExecutor(max_workers=AISLE_BATCH_SIZE) as pool:
        results = pool.map(
            lambda name: _search_aisle(kroger_service, name, location_id, token), missing
        )
        found = {
            name: aisle for name, aisle in zip(missing, results) if aisle is not None
        }
    if len(found) < len(missing):
        logger.warning(f"Kroger aisle lookup failed for {len(missing) - len(found)} items")
    if found:
        _save_aisles(household, location_id, found, picked=False)
    return get_saved_aisles(household)
