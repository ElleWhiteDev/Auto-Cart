"""Tests for recipe scraper functionality."""

import pytest
from unittest.mock import patch, MagicMock
from recipe_scraper import scrape_recipe_data, _clean_url


class TestURLCleaning:
    """Tests for URL parameter cleaning."""

    def test_clean_url_removes_utm_parameters(self):
        """Test that UTM tracking parameters are removed."""
        url = "https://www.example.com/recipe?id=123&utm_source=pinterest&utm_medium=social&utm_campaign=test"
        cleaned = _clean_url(url)
        
        assert "utm_source" not in cleaned
        assert "utm_medium" not in cleaned
        assert "utm_campaign" not in cleaned
        assert "id=123" in cleaned

    def test_clean_url_removes_facebook_tracking(self):
        """Test that Facebook tracking parameters are removed."""
        url = "https://www.example.com/recipe?id=123&fbclid=abc123"
        cleaned = _clean_url(url)
        
        assert "fbclid" not in cleaned
        assert "id=123" in cleaned

    def test_clean_url_preserves_essential_params(self):
        """Test that non-tracking parameters are preserved."""
        url = "https://www.example.com/recipe?id=256610&servings=4"
        cleaned = _clean_url(url)
        
        assert "id=256610" in cleaned
        assert "servings=4" in cleaned

    def test_clean_url_handles_invalid_url(self):
        """Test that invalid URLs are returned as-is."""
        url = "not a valid url"
        cleaned = _clean_url(url)
        
        assert cleaned == url


class TestRecipeScraperErrorHandling:
    """Tests for recipe scraper error handling."""

    @patch('recipe_scraper.extract_recipe_via_web_fetch', side_effect=RuntimeError('fetch failed'))
    @patch('recipe_scraper.requests.get')
    def test_scrape_handles_402_payment_required(self, mock_get, mock_fetch):
        """Test that 402 errors provide helpful message."""
        mock_response = MagicMock()
        mock_response.status_code = 402
        mock_response.raise_for_status.side_effect = Exception("402 Client Error: Payment Required")
        mock_get.return_value = mock_response
        
        # Mock the HTTPError properly
        from requests.exceptions import HTTPError
        http_error = HTTPError("402 Client Error: Payment Required")
        http_error.response = mock_response
        mock_response.raise_for_status.side_effect = http_error
        
        result = scrape_recipe_data("https://www.allrecipes.com/recipe/256610/")
        
        assert result["error"] is not None
        assert "payment" in result["error"].lower() or "blocked" in result["error"].lower()

    @patch('recipe_scraper.extract_recipe_via_web_fetch', side_effect=RuntimeError('fetch failed'))
    @patch('recipe_scraper.requests.get')
    def test_scrape_handles_403_forbidden(self, mock_get, mock_fetch):
        """Test that 403 errors provide helpful message."""
        mock_response = MagicMock()
        mock_response.status_code = 403
        
        from requests.exceptions import HTTPError
        http_error = HTTPError("403 Client Error: Forbidden")
        http_error.response = mock_response
        mock_response.raise_for_status.side_effect = http_error
        
        mock_get.return_value = mock_response
        
        result = scrape_recipe_data("https://www.example.com/recipe")
        
        assert result["error"] is not None
        assert "forbidden" in result["error"].lower()

    @patch('recipe_scraper.requests.get')
    def test_scrape_handles_404_not_found(self, mock_get):
        """Test that 404 errors provide helpful message."""
        mock_response = MagicMock()
        mock_response.status_code = 404
        
        from requests.exceptions import HTTPError
        http_error = HTTPError("404 Client Error: Not Found")
        http_error.response = mock_response
        mock_response.raise_for_status.side_effect = http_error
        
        mock_get.return_value = mock_response
        
        result = scrape_recipe_data("https://www.example.com/recipe")
        
        assert result["error"] is not None
        assert "not found" in result["error"].lower()

    @patch('recipe_scraper.requests.get')
    def test_scrape_handles_timeout(self, mock_get):
        """Test that timeout errors provide helpful message."""
        from requests.exceptions import Timeout
        mock_get.side_effect = Timeout("Connection timed out")
        
        result = scrape_recipe_data("https://www.example.com/recipe")
        
        assert result["error"] is not None
        assert "timed out" in result["error"].lower()

    @patch('recipe_scraper.requests.get')
    def test_scrape_cleans_url_before_fetching(self, mock_get):
        """Test that URL is cleaned before making request."""
        mock_response = MagicMock()
        mock_response.content = "<html></html>"
        mock_get.return_value = mock_response
        
        url_with_tracking = "https://www.example.com/recipe?id=123&utm_source=pinterest&utm_medium=social"
        scrape_recipe_data(url_with_tracking)
        
        # Verify the cleaned URL was used
        called_url = mock_get.call_args[0][0]
        assert "utm_source" not in called_url
        assert "utm_medium" not in called_url
        assert "id=123" in called_url



# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------

import json

from bs4 import BeautifulSoup

from recipe_scraper import (
    extract_jsonld_recipe,
    extract_microdata_recipe,
    extract_html_patterns,
)


def _jsonld_page(data):
    return BeautifulSoup(
        f'<html><head><script type="application/ld+json">{json.dumps(data)}</script></head><body></body></html>',
        "html.parser",
    )


class TestJsonLdExtraction:
    def test_finds_recipe_inside_graph(self):
        """WordPress/Yoast pages nest the Recipe inside @graph."""
        soup = _jsonld_page({
            "@context": "https://schema.org",
            "@graph": [
                {"@type": "WebPage", "name": "My Food Blog"},
                {"@type": "Recipe", "name": "Chili", "recipeIngredient": ["1 lb ground beef"]},
            ],
        })
        result = extract_jsonld_recipe(soup)
        assert result["name"] == "Chili"
        assert result["ingredients"] == ["1 lb ground beef"]

    def test_type_as_list(self):
        soup = _jsonld_page({"@type": ["Recipe", "NewsArticle"], "name": "Soup", "recipeIngredient": ["water"]})
        assert extract_jsonld_recipe(soup)["name"] == "Soup"

    def test_instructions_as_single_string_are_not_split_into_characters(self):
        soup = _jsonld_page({
            "@type": "Recipe",
            "name": "Toast",
            "recipeIngredient": ["1 slice bread"],
            "recipeInstructions": "Toast the bread.\nButter it.",
        })
        assert extract_jsonld_recipe(soup)["instructions"] == "1. Toast the bread.\n2. Butter it."

    def test_howto_sections_keep_their_steps(self):
        soup = _jsonld_page({
            "@type": "Recipe",
            "name": "Cake",
            "recipeIngredient": ["2 cups flour"],
            "recipeInstructions": [
                {"@type": "HowToSection", "name": "Make the batter", "itemListElement": [
                    {"@type": "HowToStep", "text": "Mix flour."},
                    {"@type": "HowToStep", "text": "Add eggs."},
                ]},
                {"@type": "HowToSection", "name": "Bake", "itemListElement": [
                    {"@type": "HowToStep", "text": "Bake 30 minutes."},
                ]},
            ],
        })
        assert extract_jsonld_recipe(soup)["instructions"] == (
            "Make the batter:\n1. Mix flour.\n2. Add eggs.\n\nBake:\n3. Bake 30 minutes."
        )

    def test_html_entities_and_tags_are_cleaned(self):
        soup = _jsonld_page({
            "@type": "Recipe",
            "name": "Mac &amp; Cheese",
            "recipeIngredient": ["1 cup <a href='/x'>cheddar</a> &#8211; shredded", "&amp;amp; more"],
        })
        result = extract_jsonld_recipe(soup)
        assert result["name"] == "Mac & Cheese"
        assert result["ingredients"] == ["1 cup cheddar – shredded", "& more"]

    def test_recipe_without_ingredients_is_skipped(self):
        soup = _jsonld_page({"@type": "Recipe", "name": "Teaser"})
        assert extract_jsonld_recipe(soup) is None


class TestMicrodataAndPatterns:
    def test_microdata_keeps_spaces_between_spans(self):
        soup = BeautifulSoup(
            '<div itemscope itemtype="http://schema.org/Recipe"><h1 itemprop="name">Tea</h1>'
            '<li itemprop="recipeIngredient"><span>1/4</span><span>cup</span>honey</li></div>',
            "html.parser",
        )
        assert extract_microdata_recipe(soup)["ingredients"] == ["1/4 cup honey"]

    def test_patterns_ignore_generic_ingredient_classes(self):
        """Nav menus with "ingredient" in a class name used to be scraped as ingredients."""
        soup = BeautifulSoup(
            '<h1>Site</h1><ul class="ingredient-nav-menu"><li>Shop by ingredient</li></ul>',
            "html.parser",
        )
        assert extract_html_patterns(soup) is None


class TestScrapeFallbackOrder:
    def _mock_page(self, mock_get, body):
        mock_response = MagicMock()
        mock_response.content = body
        mock_get.return_value = mock_response

    @patch("recipe_scraper.requests.get")
    def test_uses_claude_when_no_structured_data(self, mock_get, monkeypatch):
        self._mock_page(mock_get, "<html><body><main><h1>Grandma's Stew</h1><p>2 carrots</p></main></body></html>")
        calls = []

        def fake_ask(system, user, json_schema=None):
            calls.append(user)
            return json.dumps({
                "found": True,
                "name": "Grandma's Stew",
                "ingredients": ["2 carrots"],
                "instructions": [{"kind": "step", "text": "Simmer."}],
            })

        monkeypatch.setattr("models._ask_claude", fake_ask)
        result = scrape_recipe_data("https://example.com/stew")

        assert result["error"] is None
        assert result["ingredients"] == ["2 carrots"]
        assert result["instructions"] == "1. Simmer."
        assert "2 carrots" in calls[0]

    @patch("recipe_scraper.requests.get")
    def test_claude_reporting_no_recipe_is_an_error(self, mock_get, monkeypatch):
        self._mock_page(mock_get, "<html><body><p>Our top 10 dinners</p></body></html>")
        monkeypatch.setattr(
            "models._ask_claude",
            lambda *a, **k: json.dumps({"found": False, "name": "", "ingredients": [], "instructions": []}),
        )
        assert scrape_recipe_data("https://example.com/list")["error"] is not None

    @patch("recipe_scraper.requests.get")
    def test_structured_data_skips_claude(self, mock_get, monkeypatch):
        page = _jsonld_page({"@type": "Recipe", "name": "Chili", "recipeIngredient": ["1 lb beef"]})
        self._mock_page(mock_get, str(page))

        def fail(*a, **k):
            raise AssertionError("Claude should not be called")

        monkeypatch.setattr("models._ask_claude", fail)
        assert scrape_recipe_data("https://example.com/chili")["name"] == "Chili"


class TestBlockedPageFallback:
    """Sites that refuse our request are retried through Claude's web fetch tool."""

    def _blocked(self, mock_get, status):
        from requests.exceptions import HTTPError

        mock_response = MagicMock()
        mock_response.status_code = status
        error = HTTPError(f"{status} Client Error")
        error.response = mock_response
        mock_response.raise_for_status.side_effect = error
        mock_get.return_value = mock_response

    @patch("recipe_scraper.extract_recipe_via_web_fetch")
    @patch("recipe_scraper.requests.get")
    def test_403_uses_web_fetch(self, mock_get, mock_fetch):
        self._blocked(mock_get, 403)
        mock_fetch.return_value = {"name": "Pie", "ingredients": ["1 crust"], "instructions": "", "error": None}

        result = scrape_recipe_data("https://example.com/pie?utm_source=x")

        assert result["name"] == "Pie"
        mock_fetch.assert_called_once_with("https://example.com/pie")

    @patch("recipe_scraper.extract_recipe_via_web_fetch")
    @patch("recipe_scraper.requests.get")
    def test_404_does_not_use_web_fetch(self, mock_get, mock_fetch):
        self._blocked(mock_get, 404)
        assert "not found" in scrape_recipe_data("https://example.com/x")["error"].lower()
        mock_fetch.assert_not_called()


def _block(type_, **fields):
    from types import SimpleNamespace
    return SimpleNamespace(type=type_, **fields)


def _response(stop_reason, *blocks):
    from types import SimpleNamespace
    return SimpleNamespace(stop_reason=stop_reason, content=list(blocks))


_RECIPE_JSON = json.dumps({
    "found": True,
    "name": "Pie",
    "ingredients": ["1 crust", "3 apples"],
    "instructions": [{"kind": "step", "text": "Bake."}],
})


class TestExtractRecipeViaWebFetch:
    def _mock_create(self, monkeypatch, responses):
        import models
        calls = []

        def create(**kwargs):
            calls.append(kwargs)
            return responses.pop(0)

        monkeypatch.setattr(models.ai_client.beta.messages, "create", create)
        return calls

    def test_fetches_and_parses_recipe(self, monkeypatch):
        from recipe_scraper import extract_recipe_via_web_fetch
        fetched = _block("web_fetch_tool_result", content=_block("web_fetch_result"))
        calls = self._mock_create(monkeypatch, [_response("end_turn", fetched, _block("text", text=_RECIPE_JSON))])

        result = extract_recipe_via_web_fetch("https://www.example.com/pie")

        assert result["ingredients"] == ["1 crust", "3 apples"]
        tool = calls[0]["tools"][0]
        assert tool["type"] == "web_fetch_20260209"
        assert tool["allowed_domains"] == ["example.com"]
        assert "https://www.example.com/pie" in calls[0]["messages"][0]["content"]

    def test_resumes_after_pause_turn(self, monkeypatch):
        from recipe_scraper import extract_recipe_via_web_fetch
        paused = _response("pause_turn", _block("server_tool_use"))
        fetched = _block("web_fetch_tool_result", content=_block("web_fetch_result"))
        calls = self._mock_create(monkeypatch, [paused, _response("end_turn", fetched, _block("text", text=_RECIPE_JSON))])

        assert extract_recipe_via_web_fetch("https://example.com/pie")["name"] == "Pie"
        assert len(calls) == 2
        assert calls[1]["messages"][-1] == {"role": "assistant", "content": paused.content}

    def test_failed_fetch_raises(self, monkeypatch):
        from recipe_scraper import extract_recipe_via_web_fetch
        failed = _block("web_fetch_tool_result", content=_block("web_fetch_tool_error", error_code="url_not_accessible"))
        self._mock_create(monkeypatch, [_response("end_turn", failed, _block("text", text=_RECIPE_JSON))])

        with pytest.raises(RuntimeError, match="url_not_accessible"):
            extract_recipe_via_web_fetch("https://example.com/pie")

    def test_refusal_raises(self, monkeypatch):
        from recipe_scraper import extract_recipe_via_web_fetch
        self._mock_create(monkeypatch, [_response("refusal")])

        with pytest.raises(RuntimeError, match="declined"):
            extract_recipe_via_web_fetch("https://example.com/pie")
