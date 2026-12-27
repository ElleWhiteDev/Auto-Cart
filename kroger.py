"""Kroger API integration and related business logic."""

import requests
import json
import time
import base64
from typing import Optional, Dict, Any, List, Tuple
from urllib.parse import urlencode
from flask import session, redirect, url_for, g
from logging_config import logger


class KrogerAPIService:
    """Service class for Kroger API interactions."""

    def __init__(self, client_id: str, client_secret: str):
        self.client_id = client_id
        self.client_secret = client_secret
        self.base_url = "https://api.kroger.com/v1"
        self.oauth_base_url = "https://api.kroger.com/v1/connect/oauth2"
        self._app_token: Optional[str] = None
        self._app_token_expires_at = 0.0

    def _encode_client_credentials(self) -> str:
        """Encode client credentials for API authentication."""
        client_credentials = f"{self.client_id}:{self.client_secret}"
        return base64.b64encode(client_credentials.encode()).decode()

    def _get_auth_headers(self, token: str) -> Dict[str, str]:
        """Get authorization headers for API requests."""
        return {"Accept": "application/json", "Authorization": f"Bearer {token}"}

    def _get_token_headers(self) -> Dict[str, str]:
        """Get headers for token requests."""
        encoded_credentials = self._encode_client_credentials()
        return {
            "Authorization": f"Basic {encoded_credentials}",
            "Content-Type": "application/x-www-form-urlencoded",
        }

    def _make_request(
        self,
        method: str,
        url: str,
        headers: Dict[str, str],
        data: Optional[str] = None,
        params: Optional[Dict] = None,
    ) -> Optional[requests.Response]:
        """Make HTTP request with error handling."""
        try:
            if method.upper() == "GET":
                response = requests.get(url, headers=headers, params=params, timeout=10)
            elif method.upper() == "POST":
                response = requests.post(url, headers=headers, data=data, timeout=10)
            elif method.upper() == "PUT":
                response = requests.put(url, headers=headers, data=data, timeout=10)
            else:
                raise ValueError(f"Unsupported HTTP method: {method}")

            response.raise_for_status()
            return response
        except requests.exceptions.RequestException as e:
            logger.error(f"Kroger API request failed: {e}", exc_info=True)
            return None

    def _safe_get_json_value(
        self, response_json: Dict[str, Any], key: str, default: Any = None
    ) -> Any:
        """Safely extract value from JSON response."""
        return response_json.get(key, default)

    def build_oauth_url(self, base_url: str, redirect_uri: str, scope: str) -> str:
        """Build OAuth authorization URL."""
        params = {
            "client_id": self.client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": scope,
        }
        return f"{base_url}/authorize?{urlencode(params)}"

    def get_access_token(
        self, authorization_code: str, redirect_uri: str
    ) -> Tuple[Optional[str], Optional[str]]:
        """Exchange authorization code for access token."""
        scope = "cart.basic:write product.compact profile.compact"
        headers = self._get_token_headers()

        body = urlencode(
            {
                "grant_type": "authorization_code",
                "code": authorization_code,
                "redirect_uri": redirect_uri,
                "scope": scope,
            }
        )

        token_url = f"{self.oauth_base_url}/token"
        response = self._make_request("POST", token_url, headers, body)

        if response and response.status_code == 200:
            response_json = response.json()
            access_token = self._safe_get_json_value(response_json, "access_token")
            refresh_token = self._safe_get_json_value(response_json, "refresh_token")
            return access_token, refresh_token

        return None, None

    def refresh_access_token(
        self, refresh_token: str
    ) -> Tuple[Optional[str], Optional[str]]:
        """Refresh the access token."""
        headers = self._get_token_headers()

        body = urlencode(
            {"grant_type": "refresh_token", "refresh_token": refresh_token}
        )

        token_url = f"{self.oauth_base_url}/token"
        response = self._make_request("POST", token_url, headers, body)

        if response and response.status_code == 200:
            response_json = response.json()
            new_access_token = self._safe_get_json_value(response_json, "access_token")
            new_refresh_token = self._safe_get_json_value(
                response_json, "refresh_token"
            )
            return new_access_token, new_refresh_token

        return None, None

    def get_app_token(self) -> Optional[str]:
        """Get a token for product searches that don't need anyone's Kroger login."""
        if self._app_token and time.time() < self._app_token_expires_at:
            return self._app_token
        if not self.client_id or not self.client_secret:
            return None

        body = urlencode(
            {"grant_type": "client_credentials", "scope": "product.compact"}
        )
        response = self._make_request(
            "POST", f"{self.oauth_base_url}/token", self._get_token_headers(), body
        )
        if not response:
            return None

        response_json = response.json()
        self._app_token = response_json.get("access_token")
        # Renew a minute early so a token can't expire partway through a lookup
        self._app_token_expires_at = time.time() + response_json.get("expires_in", 0) - 60
        return self._app_token

    def get_profile_id(self, token: str) -> Optional[str]:
        """Fetch the Kroger Profile ID."""
        profile_url = f"{self.base_url}/identity/profile"
        headers = self._get_auth_headers(token)

        response = self._make_request("GET", profile_url, headers)

        if response and response.status_code == 200:
            response_json = response.json()
            return self._safe_get_json_value(response_json, "data", {}).get("id")

        logger.warning(
            f"Failed to get profile ID: {response.content if response else 'No response'}"
        )
        return None

    def get_stores(
        self, zipcode: str, token: str, limit: int = 5
    ) -> Optional[List[Tuple[str, str, str]]]:
        """Fetch Kroger stores based on zipcode."""
        api_url = f"{self.base_url}/locations"
        params = {
            "filter.zipCode.near": zipcode,
            "filter.limit": limit,
            "filter.chain": "Kroger",
        }
        headers = self._get_auth_headers(token)

        response = self._make_request("GET", api_url, headers, params=params)

        if response and response.status_code == 200:
            stores = []
            data = self._safe_get_json_value(response.json(), "data", [])

            for store in data:
                address_info = self._safe_get_json_value(store, "address", {})
                address = self._safe_get_json_value(address_info, "addressLine1", "")
                city = self._safe_get_json_value(address_info, "city", "")
                location_id = self._safe_get_json_value(store, "locationId", "")

                if address and city and location_id:
                    stores.append((address, city, location_id))

            return stores

        return None

    def search_products(
        self, ingredient: str, location_id: str, token: str, limit: int = 10
    ) -> Optional[Dict]:
        """Search for products by ingredient name."""
        api_url = f"{self.base_url}/products"
        params = {
            "filter.term": ingredient,
            "filter.locationId": location_id,
            "filter.limit": limit,
        }
        headers = self._get_auth_headers(token)

        response = self._make_request("GET", api_url, headers, params=params)

        if response and response.status_code == 200:
            return response.json()

        logger.warning(f"Failed to fetch data for ingredient: {ingredient}")
        return None

    def add_items_to_cart(
        self, items: List[Dict], token: str, location_id: str = None
    ) -> bool:
        """Add items to user's Kroger cart."""
        # Prepare items with required fields
        prepared_items = []
        for item in items:
            prepared_item = {
                "quantity": item.get("quantity", 1),
                "upc": item.get("upc"),
                "modality": item.get("modality", "PICKUP"),
                "allowSubstitutes": item.get("allowSubstitutes", True),
                "specialInstructions": item.get("specialInstructions", ""),
            }
            # Add locationId if provided - this is CRITICAL for availability
            if location_id:
                prepared_item["locationId"] = location_id

            prepared_items.append(prepared_item)

        logger.debug(
            f"Adding {len(prepared_items)} items to cart for location {location_id}"
        )
        logger.debug(f"Prepared items: {prepared_items}")

        url = f"{self.base_url}/cart/add"
        headers = self._get_auth_headers(token)
        headers["Content-Type"] = "application/json"

        data = json.dumps({"items": prepared_items})
        logger.debug(f"Request data: {data}")

        # Kroger's cart endpoint intermittently returns 5xx; retrying usually
        # succeeds. Read timeouts are NOT retried: Kroger may have processed the
        # add, and cart/add is additive, so a retry could double quantities.
        # 3 attempts x 7s + backoff stays under gunicorn's 30s worker timeout.
        attempts = 3
        for attempt in range(1, attempts + 1):
            try:
                response = requests.put(url, headers=headers, data=data, timeout=7)
            except requests.exceptions.ReadTimeout as e:
                logger.error(f"Kroger cart add timed out (not retried): {e}")
                return False
            except requests.exceptions.ConnectionError as e:
                logger.warning(f"Kroger cart add connection failed (attempt {attempt}/{attempts}): {e}")
                if attempt < attempts:
                    time.sleep(0.75 * attempt)
                    continue
                return False
            except requests.exceptions.RequestException as e:
                logger.error(f"Kroger cart add request failed: {e}", exc_info=True)
                return False

            if 200 <= response.status_code < 300:
                logger.info(f"Successfully added items to cart (attempt {attempt})")
                return True

            if response.status_code >= 500 and attempt < attempts:
                logger.warning(
                    f"Kroger cart add returned {response.status_code} "
                    f"(attempt {attempt}/{attempts}); retrying"
                )
                time.sleep(0.75 * attempt)
                continue

            logger.error(
                f"Failed to add items to cart (status code: {response.status_code}): "
                f"{response.text[:300]}"
            )
            return False

        return False


class KrogerSessionManager:
    """Manages Kroger-related session data."""

    @staticmethod
    def initialize_kroger_session():
        """Initialize Kroger-specific session values."""
        kroger_defaults = {"products_for_cart": [], "items_to_choose_from": []}

        for key, default_value in kroger_defaults.items():
            if key not in session:
                session[key] = default_value

    @staticmethod
    def clear_kroger_session_data():
        """Clear Kroger-related session data after cart operations or exit."""
        session_keys_to_clear = [
            "products_for_cart",
            "items_to_choose_from",
            "location_id",
            "stores",
            "ingredient_details",
            "current_ingredient_detail",
            "skipped_ingredients",
            "skipped_grocery_list_item_ids",
        ]

        for key in session_keys_to_clear:
            session.pop(key, None)

        session["show_modal"] = False

    @staticmethod
    def store_selected_store(store_id: str):
        """Store user selected store ID in session."""
        session["location_id"] = store_id

    @staticmethod
    def store_stores(stores: List[Tuple[str, str, str]]):
        """Store available stores in session."""
        session["stores"] = stores

    @staticmethod
    def get_ingredient_names_from_grocery_list():
        """Get ingredient details from current pantry list, skipping pantry staples."""
        if not session.get("ingredient_details"):
            from models import PantryStaple
            staple_names: set = set()
            if g.household:
                staple_names = {
                    s.ingredient_name
                    for s in PantryStaple.query.filter_by(
                        household_id=g.household.id
                    ).all()
                }

            ingredient_details = []
            for item in g.grocery_list.items:
                ingredient = item.recipe_ingredient
                if ingredient.ingredient_name.lower() in staple_names:
                    continue
                ingredient_details.append(
                    {
                        "name": ingredient.ingredient_name,
                        "quantity": ingredient.quantity,
                        "measurement": ingredient.measurement,
                        "grocery_list_item_id": item.id,
                    }
                )
            session["ingredient_details"] = ingredient_details
        return session.get("ingredient_details", [])

    @staticmethod
    def get_next_ingredient() -> Optional[Dict]:
        """Get next ingredient to search for."""
        ingredient_details = session.get("ingredient_details", [])
        return ingredient_details.pop(0) if ingredient_details else None

    @staticmethod
    def store_product_choices(
        products: List[Dict], current_ingredient_detail: Dict = None
    ):
        """Store product choices in session."""
        session["items_to_choose_from"] = products
        session["current_ingredient_detail"] = current_ingredient_detail

    @staticmethod
    def add_product_to_cart(product_id: str, quantity: int = 1) -> bool:
        """Add selected product to cart session with quantity."""
        # Initialize session defaults if they don't exist
        if "products_for_cart" not in session:
            session["products_for_cart"] = []
        if "items_to_choose_from" not in session:
            session["items_to_choose_from"] = []

        logger.debug(f"Adding product {product_id} with quantity {quantity} to cart")
        logger.debug(
            f"Current items_to_choose_from: {session.get('items_to_choose_from', [])}"
        )
        logger.debug(
            f"Current products_for_cart: {session.get('products_for_cart', [])}"
        )

        for item in session.get("items_to_choose_from", []):
            logger.debug(f"Checking item: {item}")
            if item["id"] == product_id:
                # Store product with quantity
                session["products_for_cart"].append(
                    {
                        "upc": item["id"],
                        "quantity": quantity,
                        "name": item.get("name"),
                        "price": item.get("price"),
                        "promo_price": item.get("promo_price"),
                        "on_sale": item.get("on_sale", False),
                        "savings": item.get("savings"),
                    }
                )
                session["items_to_choose_from"] = []
                logger.info(
                    f"Added {product_id} (qty: {quantity}) to cart. New cart: {session['products_for_cart']}"
                )
                return True

        logger.warning(f"Product {product_id} not found in items_to_choose_from")
        return False

    @staticmethod
    def add_multiple_products_to_cart(
        product_ids: List[str], quantities: List[int]
    ) -> bool:
        """Add multiple selected products to cart session."""
        if "products_for_cart" not in session:
            session["products_for_cart"] = []
        if "items_to_choose_from" not in session:
            session["items_to_choose_from"] = []

        logger.debug(
            f"Adding multiple products: {product_ids} with quantities: {quantities}"
        )

        items_dict = {
            item["id"]: item for item in session.get("items_to_choose_from", [])
        }

        for product_id, quantity in zip(product_ids, quantities):
            if product_id in items_dict:
                item = items_dict[product_id]
                session["products_for_cart"].append(
                    {
                        "upc": product_id,
                        "quantity": quantity,
                        "name": item.get("name"),
                        "price": item.get("price"),
                        "promo_price": item.get("promo_price"),
                        "on_sale": item.get("on_sale", False),
                        "savings": item.get("savings"),
                    }
                )
                logger.info(f"Added {product_id} (qty: {quantity}) to cart")

        session["items_to_choose_from"] = []
        return True

    @staticmethod
    def has_more_ingredients() -> bool:
        """Check if there are more ingredients to process."""
        return bool(session.get("ingredient_details"))

    @staticmethod
    def get_cart_products() -> List[Dict[str, Any]]:
        """Get products selected for cart with quantities."""
        cart_products = session.get("products_for_cart", [])
        logger.debug(f"Getting cart products: {cart_products}")
        return cart_products

    @staticmethod
    def get_cart_savings() -> Tuple[List[Dict[str, Any]], float]:
        """Get selected products currently on sale and the total savings across quantities."""
        on_sale_items = [
            item
            for item in session.get("products_for_cart", [])
            if isinstance(item, dict) and item.get("on_sale") and item.get("savings")
        ]
        total_savings = round(
            sum(item["savings"] * item.get("quantity", 1) for item in on_sale_items), 2
        )
        return on_sale_items, total_savings

    @staticmethod
    def track_skipped_ingredient(
        ingredient_name: str, grocery_list_item_id: Optional[int] = None
    ):
        """Track ingredients that were skipped."""
        if "skipped_ingredients" not in session:
            session["skipped_ingredients"] = []
        session["skipped_ingredients"].append(ingredient_name)

        if grocery_list_item_id is not None:
            if "skipped_grocery_list_item_ids" not in session:
                session["skipped_grocery_list_item_ids"] = []
            session["skipped_grocery_list_item_ids"].append(grocery_list_item_id)

        logger.info(f"Skipped ingredient: {ingredient_name}")

    @staticmethod
    def get_skipped_ingredients() -> List[str]:
        """Get list of skipped ingredients."""
        return session.get("skipped_ingredients", [])

    @staticmethod
    def get_skipped_grocery_list_item_ids() -> List[int]:
        """Get grocery-list item IDs corresponding to skipped ingredients."""
        return session.get("skipped_grocery_list_item_ids", [])

    @staticmethod
    def clear_skipped_ingredients():
        """Clear the skipped ingredients list."""
        session.pop("skipped_ingredients", None)
        session.pop("skipped_grocery_list_item_ids", None)


class KrogerWorkflow:
    """Handles Kroger integration workflow logic."""

    def __init__(self, kroger_service: KrogerAPIService):
        self.kroger_service = kroger_service
        self.session_manager = KrogerSessionManager()

    def handle_authentication(
        self,
        user,
        oauth_base_url: str,
        redirect_url: str,
        success_redirect_url: Optional[str] = None,
    ) -> str:
        """Handle Kroger authentication workflow with persistent tokens."""
        success_redirect_url = success_redirect_url or (
            url_for("main.homepage") + "#modal-zipcode"
        )

        # Check if we have existing tokens
        if user.oauth_token and user.refresh_token:
            logger.info("Found existing tokens - testing validity")

            # Test if current token is valid by making a simple API call
            if self._test_token_validity(user.oauth_token):
                logger.info("Existing token is valid - skipping auth")
                return success_redirect_url

            logger.info("Existing token invalid - attempting refresh")
            # Try to refresh the token
            new_access_token, new_refresh_token = (
                self.kroger_service.refresh_access_token(user.refresh_token)
            )

            if new_access_token and new_refresh_token:
                logger.info("Token refresh successful")
                user.oauth_token = new_access_token
                user.refresh_token = new_refresh_token
                # Save to database
                from models import db

                db.session.commit()
                return success_redirect_url
            else:
                logger.warning("Token refresh failed - clearing tokens")
                # Clear invalid tokens
                user.oauth_token = None
                user.refresh_token = None
                user.profile_id = None
                from models import db

                db.session.commit()

        # No valid tokens - redirect to OAuth
        scope = "cart.basic:write product.compact profile.compact"
        auth_url = self.kroger_service.build_oauth_url(
            oauth_base_url, redirect_url, scope
        )
        logger.info("No valid tokens - redirecting to auth")
        return auth_url

    def _test_token_validity(self, token: str) -> bool:
        """Test if a token is valid by making a simple API call."""
        try:
            profile_id = self.kroger_service.get_profile_id(token)
            return profile_id is not None
        except Exception as e:
            logger.debug(f"Token validation failed: {e}")
            return False

    def handle_callback(self, authorization_code: str, user, redirect_url: str) -> bool:
        """Handle OAuth callback and token management."""
        try:
            access_token, refresh_token = self.kroger_service.get_access_token(
                authorization_code, redirect_url
            )
            if access_token and refresh_token:
                profile_id = self.kroger_service.get_profile_id(access_token)
                user.oauth_token = access_token
                user.refresh_token = refresh_token
                user.profile_id = profile_id
                # Save to database
                from models import db

                db.session.commit()
                logger.info("New tokens saved to database")
                return True
            else:
                logger.error("Failed to get tokens from authorization code")
                return False
        except Exception as e:
            logger.error(f"Error in callback handling: {e}", exc_info=True)
            return False

    def handle_location_search(self, zipcode: str, token: str) -> str:
        """Handle store location search and return redirect URL."""
        stores = self.kroger_service.get_stores(zipcode, token)
        if stores:
            self.session_manager.store_stores(stores)
            return url_for("main.homepage") + "#modal-store"
        else:
            return url_for("main.homepage") + "#modal-zipcode"

    def handle_store_selection(self, store_id: str) -> str:
        """Handle store selection and return redirect URL."""
        self.session_manager.store_selected_store(store_id)
        return url_for("kroger.kroger_product_search")

    def handle_product_search(self, token: str) -> str:
        """Handle product search workflow and return redirect URL."""
        self.session_manager.get_ingredient_names_from_grocery_list()
        next_ingredient_detail = self.session_manager.get_next_ingredient()

        if next_ingredient_detail:
            response = self.kroger_service.search_products(
                next_ingredient_detail["name"], session.get("location_id"), token
            )
            if response:
                products = parse_kroger_products(response)
                self.session_manager.store_product_choices(
                    products, next_ingredient_detail
                )

        return url_for("main.homepage") + "#modal-ingredient"

    def handle_item_choice(self, product_id: str) -> str:
        """Handle user's product choice and return redirect URL."""
        self.session_manager.add_product_to_cart(product_id)

        if self.session_manager.has_more_ingredients():
            return url_for("kroger.kroger_product_search")
        else:
            return url_for("kroger.kroger_send_to_cart")

    def handle_send_to_cart(self, token: str) -> bool:
        """Handle sending items to Kroger cart and report whether it succeeded."""
        cart_products = self.session_manager.get_cart_products()
        location_id = session.get("location_id")

        logger.info(
            f"Sending {len(cart_products)} items to cart for location {location_id}"
        )
        logger.debug(f"Cart products: {cart_products}")

        # Build items list with quantities
        items = []
        for product in cart_products:
            # Handle both old format (string) and new format (dict)
            if isinstance(product, dict):
                items.append(
                    {
                        "quantity": product.get("quantity", 1),
                        "upc": product.get("upc"),
                        "modality": "PICKUP",
                    }
                )
            else:
                # Legacy format - just a UPC string
                items.append({"quantity": 1, "upc": product, "modality": "PICKUP"})

        logger.debug(f"Items to send: {items}")

        if not items:
            logger.warning("Refusing to send an empty cart to Kroger")
            return False

        success = self.kroger_service.add_items_to_cart(items, token, location_id)
        logger.info(f"Add to cart success: {success}")

        if success:
            self.session_manager.clear_kroger_session_data()

        return success

    def ensure_valid_token(self, user) -> Optional[str]:
        """Ensure user has a valid token, refreshing if necessary."""
        if not user.oauth_token or not user.refresh_token:
            return None

        # Test current token
        if self._test_token_validity(user.oauth_token):
            return user.oauth_token

        # Try to refresh
        logger.info("Token expired, attempting refresh...")
        new_access_token, new_refresh_token = self.kroger_service.refresh_access_token(
            user.refresh_token
        )

        if new_access_token and new_refresh_token:
            user.oauth_token = new_access_token
            user.refresh_token = new_refresh_token
            from models import db

            db.session.commit()
            logger.info("Token refreshed successfully")
            return new_access_token

        # Refresh failed - clear tokens
        logger.warning("Token refresh failed - clearing tokens")
        user.oauth_token = None
        user.refresh_token = None
        user.profile_id = None
        from models import db

        db.session.commit()
        return None


def get_product_aisle(product_data: Dict) -> str:
    """Aisle description from a Kroger product, or "" if it has none."""
    aisle_locations = product_data.get("aisleLocations") or []
    return (aisle_locations[0].get("description") or "") if aisle_locations else ""


def parse_kroger_products(json_response: Dict) -> List[Dict[str, str]]:
    """Parse Kroger product response for customer selection."""
    products_data = json_response.get("data", [])
    items_to_choose_from = []

    for product_data in products_data:
        items_info = product_data.get("items", [{}])
        price_info = items_info[0].get("price", {}) if items_info else {}
        regular_price = price_info.get("regular")
        promo_price = price_info.get("promo")
        on_sale = (
            isinstance(regular_price, (int, float))
            and isinstance(promo_price, (int, float))
            and 0 < promo_price < regular_price
        )

        # Extract fulfillment information. Kroger's fulfillment object has no
        # "pickup" field - curbside is the pickup equivalent we add items with
        # (see modality="PICKUP" in add_items_to_cart).
        fulfillment_info = items_info[0].get("fulfillment", {}) if items_info else {}
        # Only set availability if fulfillment data exists, otherwise None (unknown)
        pickup_available = None
        if fulfillment_info and "curbside" in fulfillment_info:
            pickup_available = fulfillment_info.get("curbside")

        # Skip items confirmed unavailable for pickup; keep unknown-availability items
        if pickup_available is False:
            continue

        # Extract image URL (prefer medium size, fallback to other sizes)
        image_url = None
        images = product_data.get("images", [])
        if images:
            # Look for front-facing image
            front_image = next(
                (img for img in images if img.get("perspective") == "front"), images[0]
            )
            sizes = front_image.get("sizes", [])
            if sizes:
                # Prefer medium size, fallback to other available sizes
                size_preference = ["medium", "large", "small", "thumbnail", "xlarge"]
                for preferred_size in size_preference:
                    size_obj = next(
                        (s for s in sizes if s.get("size") == preferred_size), None
                    )
                    if size_obj:
                        image_url = size_obj.get("url")
                        break
                # If no preferred size found, use the first available
                if not image_url and sizes:
                    image_url = sizes[0].get("url")

        product = {
            "name": product_data.get("description", "N/A"),
            "id": product_data.get("upc", "N/A"),
            "price": regular_price if regular_price is not None else "N/A",
            "promo_price": promo_price if on_sale else None,
            "on_sale": on_sale,
            "savings": round(regular_price - promo_price, 2) if on_sale else None,
            "image_url": image_url,
            "brand": product_data.get("brand", ""),
            "size": items_info[0].get("size", "") if items_info else "",
            "available": pickup_available,
            "aisle": get_product_aisle(product_data),
        }
        items_to_choose_from.append(product)

    return items_to_choose_from
