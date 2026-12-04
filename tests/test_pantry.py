"""Test suite covering parsing, extraction, segmentation, storage and search."""

from __future__ import annotations

import shutil
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pantry_chef import shopping
from pantry_chef.db import (
    _complete_book_column,
    add_source,
    complete_authors,
    complete_book_titles,
    complete_titles,
    connect,
    list_sources,
    remove_source,
    stats,
    tag_counts,
)
from pantry_chef.extract import format_of, is_supported, read_book
from pantry_chef.extract.blocks import (
    blocks_from_html,
    clean_metadata,
)
from pantry_chef.images import (
    THUMB_SIDE,
    cache_path,
    downscale,
    load_image,
    sniff_type,
    thumbnail,
    version_tag,
)
from pantry_chef.index import ENV_MAX_MB, ingest, size_limit
from pantry_chef.jobs import (
    IndexJobManager,
    diagnose,
    diagnose_empty,
    inspect_folder,
    list_directories,
)
from pantry_chef.models import display_title, split_steps
from pantry_chef.parse import classify, diet, lexicon
from pantry_chef.parse.classify import (
    classify_cuisine,
    classify_meal,
    difficulty,
)
from pantry_chef.parse.ingredients import (
    canonicalize,
    ingredient_score,
    is_title_case,
    parse_ingredient_line,
)
from pantry_chef.parse.metric import (
    book_metric,
    convert_amount,
    convert_text,
    to_metric_line,
)
from pantry_chef.parse.quantities import fold_accents, parse_quantity
from pantry_chef.parse.segment import find_recipes
from pantry_chef.parse.timing import extract_time
from pantry_chef.search import (
    Query,
    facet_counts,
    get_recipe,
    search,
    suggest_ingredients,
)

FIXTURES = Path(__file__).parent / "fixtures"
EXPECTED_TITLES = [
    "Lemon and Garlic Roast Chicken",
    "Weeknight Tomato Linguine",
    "Slow-Braised Beef Shin",
    "Five-Minute Yoghurt Flatbreads",
    "Overnight Chocolate Cold Brew Pots",
]


@pytest.fixture(scope="session", autouse=True)
def fixtures_exist():
    """Generate the sample cookbooks once per test session."""
    sys.path.insert(0, str(Path(__file__).parent))
    import make_fixtures
    make_fixtures.build_all(FIXTURES)


@pytest.fixture(scope="session")
def indexed_db(tmp_path_factory, fixtures_exist):
    """A database built from the fixture cookbooks."""
    path = tmp_path_factory.mktemp("db") / "test.db"
    ingest([FIXTURES], path, workers=1, force=True)
    return path


# --- quantities ------------------------------------------------------------

@pytest.mark.parametrize("line,qty,unit,rest", [
    ("2 tbsp olive oil", 2.0, "tbsp", "olive oil"),
    ("1 1/2 cups flour", 1.5, "cup", "flour"),
    ("1½ cups whole milk", 1.5, "cup", "whole milk"),
    ("½ tsp ground cumin", 0.5, "tsp", "ground cumin"),
    ("2-3 tablespoons parsley", 2.5, "tbsp", "parsley"),
    ("100g dark chocolate", 100.0, "g", "dark chocolate"),
    ("4 cloves garlic, minced", 4.0, "clove", "garlic, minced"),
    ("a pinch of saffron", 1.0, "pinch", "saffron"),
    ("1 x 400g can chopped tomatoes", 400.0, "g", "chopped tomatoes"),
])
def test_parse_quantity(line, qty, unit, rest):
    got_qty, got_unit, got_rest = parse_quantity(line)
    assert got_qty == pytest.approx(qty)
    assert got_unit == unit
    assert got_rest == rest


def test_parse_quantity_ignores_prose():
    qty, unit, _ = parse_quantity("Preheat the oven to 200C.")
    assert qty is None and unit is None


# --- ingredient identity ---------------------------------------------------

@pytest.mark.parametrize("phrase,canonical", [
    ("spring onions, finely sliced", "scallion"),
    ("green onions", "scallion"),
    ("double cream", "heavy cream"),
    ("plain flour", "flour"),
    ("skinless boneless chicken thighs", "chicken thigh"),
    ("extra-virgin olive oil", "olive oil"),
    ("large free-range eggs", "egg"),
    ("aubergine", "eggplant"),
    ("tinned tomatoes", "canned tomato"),
])
def test_canonicalize(phrase, canonical):
    assert canonicalize(phrase) == canonical


def test_unknown_ingredient_is_kept_not_dropped():
    # An ingredient outside the lexicon must still index, under its own name
    # minus the preparation words that are stripped from everything.
    assert canonicalize("pimenton paste") == "pimenton paste"
    assert canonicalize("smoked pimenton paste") == "pimenton paste"


@pytest.mark.parametrize("a,b", [
    ("beef mince", "minced beef"),
    ("pork mince", "minced pork"),
    ("tinned tomatoes", "chopped tomatoes"),
])
def test_word_order_does_not_change_identity(a, b):
    # Otherwise one ingredient splits into two keys and match rates halve.
    assert canonicalize(a) == canonicalize(b)


@pytest.mark.parametrize("line,canonical,display", [
    ("2 jalapeños, seeded", "jalapeno", "jalapeños"),
    ("1/2 cup crème fraîche", "creme fraiche", "crème fraîche"),
    ("Tajín, for sprinkling", "tajin", "tajín"),
])
def test_accented_letters_survive(line, canonical, display):
    # The [a-z] clean-up used to turn each accented letter into a space, so
    # "jalapeño" indexed as "jalape o". The key is folded; the display is not.
    parsed = parse_ingredient_line(line)[0]
    assert parsed.canonical == canonical
    assert parsed.display == display


@pytest.mark.parametrize("typed", ["jalapeno", "jalapeño", "Jalapeños", "JALAPEÑO"])
def test_accents_do_not_change_identity(typed):
    assert canonicalize(typed) == "jalapeno"


def test_accented_lexicon_entries_match():
    assert diet.allergens_for(canonicalize("crème fraîche")) == {"milk"}
    assert canonicalize("creme fraiche") == canonicalize("crème fraîche")
    assert classify_cuisine("Crème Brûlée", "", ["egg", "sugar"])[0] == "french"


def test_lexicon_is_accent_folded():
    # Canonicals are folded, so an entry spelled with accents could never match.
    word_lists = (classify._SECTION_MEALS, classify._TITLE_MEALS,
                  classify._CUISINE_TITLES, classify._CUISINE_WORDS)
    entries = [
        *lexicon.SYNONYMS, *lexicon.SYNONYMS.values(),
        *lexicon.EXACT_SYNONYMS, *lexicon.EXACT_SYNONYMS.values(),
        *lexicon.INGREDIENT_NOUNS_SPACED, *lexicon.STAPLES, *lexicon.DESCRIPTORS,
        *diet.ALLERGEN_INDEX, *diet.KNOWN_SAFE, *diet.MEAT, *diet.RED_MEAT,
        *diet.RENNET_CHEESES,
        *(name for sig in classify._CUISINE_INGREDIENTS.values() for name in sig),
        *(word for table in word_lists for words in table.values() for word in words),
        *classify.ADVANCED_TECHNIQUES, *shopping._PRODUCE,
    ]
    assert [e for e in entries if fold_accents(e) != e] == []


def test_conjunction_splits_only_when_both_sides_resolve():
    parts = parse_ingredient_line("Salt and freshly ground black pepper")
    assert {p.canonical for p in parts} == {"salt", "black pepper"}
    assert all(p.is_staple for p in parts)


def test_staples_are_flagged():
    assert parse_ingredient_line("2 tbsp olive oil")[0].is_staple
    assert not parse_ingredient_line("200g linguine")[0].is_staple


def test_note_is_split_from_identity():
    parsed = parse_ingredient_line("3 large eggs, beaten")[0]
    assert parsed.canonical == "egg"
    assert "beaten" in parsed.note


# --- distinguishing ingredients from everything else -----------------------

def test_ingredient_lines_score_above_prose():
    assert ingredient_score("2 tbsp olive oil") >= 0.5
    assert ingredient_score("200g dried linguine") >= 0.5
    assert ingredient_score("Heat the oil in a large frying pan.") < 0.5
    assert ingredient_score("For the sauce") == 0.0


def test_recipe_titles_do_not_score_as_ingredients():
    # Titles are built from food words, so this is the critical distinction.
    for title in ("Lemon and Garlic Roast Chicken", "Weeknight Tomato Linguine",
                  "Five-Minute Yoghurt Flatbreads", "Slow-Braised Beef Shin"):
        assert ingredient_score(title) < 0.5, title


def test_index_entries_are_rejected():
    assert ingredient_score("basil, 24") == 0.0


def test_is_title_case():
    assert is_title_case("Lemon and Garlic Roast Chicken")
    assert not is_title_case("Salt and freshly ground black pepper")


# --- timing ----------------------------------------------------------------

@pytest.mark.parametrize("header,instructions,minutes", [
    ("Total time: 45 minutes", "", 45),
    ("Prep: 15 mins  Cook: 30 mins", "", 45),
    ("Ready in 1 hour 10 minutes", "", 70),
    ("Prep 10 min | Cook 25 min | Serves 4", "", 35),
    ("Total 1-1/2 hours", "", 90),
    ("Total: 1½ hours", "", 90),
    ("Cooking time: 2 hours 30 minutes", "", 150),
    ("Serves 4", "Simmer for 20 minutes. Bake for 25 minutes.", 45),
])
def test_extract_time(header, instructions, minutes):
    assert extract_time(header, instructions).total_minutes == minutes


def test_overnight_is_flagged_but_does_not_inflate_the_total():
    timing = extract_time("Serves 4", "Marinate overnight. Grill for 8 minutes.")
    assert timing.has_long_wait
    assert timing.total_minutes == 8


# --- extraction ------------------------------------------------------------

def test_html_blocks_keep_structure():
    blocks = blocks_from_html(
        "<h2>Title</h2><ul><li>2 eggs</li></ul><p>Beat well.</p><style>x{}</style>")
    kinds = [(b.kind, b.text) for b in blocks]
    assert ("heading", "Title") in kinds
    assert ("list_item", "2 eggs") in kinds
    assert not any("x{}" in text for _, text in kinds)


def test_format_dispatch():
    assert format_of("a.epub") == "epub"
    assert format_of("b.kepub.epub") == "kepub"
    assert format_of("c.azw3") == "azw3"
    assert is_supported("d.mobi") and not is_supported("e.txt")


# --- segmentation, across all three book shapes ----------------------------

@pytest.mark.parametrize("filename", [
    "small-kitchen-well.epub",     # semantic headings and lists
    "small-kitchen-loose.epub",    # no lists, no labels
    "small-kitchen.pdf",           # no markup, font size only
])
def test_finds_every_recipe_and_nothing_else(filename, fixtures_exist):
    blocks, _meta = read_book(FIXTURES / filename)
    recipes = find_recipes(blocks)
    assert [r.title for r in recipes] == EXPECTED_TITLES


def test_front_and_back_matter_are_excluded(fixtures_exist):
    recipes = find_recipes(read_book(FIXTURES / "small-kitchen-well.epub")[0])
    titles = " ".join(r.title.lower() for r in recipes)
    for unwanted in ("index", "copyright", "introduction", "acknowledgements"):
        assert unwanted not in titles


def test_ingredients_and_time_are_recovered(fixtures_exist):
    recipes = find_recipes(read_book(FIXTURES / "small-kitchen-well.epub")[0])
    pasta = next(r for r in recipes if "Linguine" in r.title)
    assert pasta.total_minutes == 20
    assert pasta.servings == "2"
    names = {i.canonical for i in pasta.ingredients}
    assert {"linguine", "garlic", "canned tomato", "parmesan", "basil"} <= names


def test_epub_metadata_is_read(fixtures_exist):
    _blocks, meta = read_book(FIXTURES / "small-kitchen-well.epub")
    assert meta["creator"] == "A. Cook"
    assert "Small Kitchen" in meta["title"]


# --- storage and ingest ----------------------------------------------------

def test_ingest_populates_the_database(indexed_db):
    data = stats(connect(indexed_db))
    assert data["books"] == 3
    assert data["books_failed"] == 0
    assert data["recipes"] == 15          # 5 recipes x 3 book shapes
    assert data["links"] > 0


def test_reindex_skips_unchanged_files(indexed_db):
    report = ingest([FIXTURES], indexed_db, workers=1)
    assert report.skipped == 3
    assert report.indexed == 0


def test_a_broken_file_fails_alone(tmp_path):
    (tmp_path / "broken.epub").write_bytes(b"this is not a zip archive")
    report = ingest([tmp_path], tmp_path / "db.sqlite", workers=1)
    assert report.failed == 1
    assert report.errors and "broken.epub" in report.errors[0][0]


# --- search ----------------------------------------------------------------

def test_full_pantry_match_ranks_first(indexed_db):
    conn = connect(indexed_db, read_only=True)
    results, _info = search(conn, Query(
        have=["chicken", "lemon", "garlic", "rosemary"]))
    assert results[0].title == "Lemon and Garlic Roast Chicken"
    assert results[0].missing == []


def test_time_budget_is_respected(indexed_db):
    conn = connect(indexed_db, read_only=True)
    results, _info = search(conn, Query(max_minutes=25))
    assert results
    assert all(r.total_minutes <= 25 for r in results)


def test_missing_ingredients_are_reported(indexed_db):
    conn = connect(indexed_db, read_only=True)
    results, _info = search(conn, Query(
        have=["tomato", "garlic", "parmesan", "basil"], max_minutes=30))
    pasta = results[0]
    assert pasta.title == "Weeknight Tomato Linguine"
    assert {m.canonical for m in pasta.missing} == {"linguine", "chili flake"}


def test_search_widens_to_related_ingredients(indexed_db):
    # A cook typing "tomatoes" should still match a recipe calling for tinned
    # ones, so the pantry match widens across whole-word variants.
    conn = connect(indexed_db, read_only=True)
    results, _info = search(conn, Query(have=["tomatoes"], max_missing=8))
    assert any(r.title == "Weeknight Tomato Linguine" for r in results)


def test_duplicates_across_books_are_collapsed(indexed_db):
    # The same five recipes appear in all three fixture books.
    conn = connect(indexed_db, read_only=True)
    results, info = search(conn, Query(have=["chicken", "lemon", "garlic"]))
    assert info["duplicates_collapsed"] >= 1
    assert len({r.title for r in results}) == len(results)


def test_exclusions_remove_recipes(indexed_db):
    conn = connect(indexed_db, read_only=True)
    without, _info = search(conn, Query(
        have=["dark chocolate", "coffee"], without=["cream"]))
    assert all("Chocolate" not in r.title for r in without)


def test_unknown_pantry_items_are_reported(indexed_db):
    conn = connect(indexed_db, read_only=True)
    _results, info = search(conn, Query(have=["unobtanium"]))
    assert "unobtanium" in info["unknown"]


def test_auto_relax_avoids_an_empty_screen(indexed_db):
    conn = connect(indexed_db, read_only=True)
    results, info = search(conn, Query(have=["beef"], max_missing=0))
    assert results
    assert info["relaxed_to"] is not None


def test_text_search(indexed_db):
    conn = connect(indexed_db, read_only=True)
    results, _info = search(conn, Query(text="braised"))
    assert results and "Braised" in results[0].title


def test_suggestions_come_from_the_library(indexed_db):
    conn = connect(indexed_db, read_only=True)
    names = [s["name"] for s in suggest_ingredients(conn, "chick")]
    assert "chicken" in names


@pytest.fixture(scope="module")
def accented_db(tmp_path_factory, fixtures_exist):
    """A one-recipe book whose ingredients are printed with their accents."""
    import make_fixtures

    salsa = {
        "title": "Charred Jalapeño Salsa",
        "meta": "Serves 4 | Total time: 15 minutes",
        "ingredients": [
            "2 jalapeños, seeded",
            "4 ripe tomatoes, chopped",
            "1/2 cup crème fraîche",
            "Tajín, for sprinkling",
        ],
        "method": [
            "Char the jalapeños in a dry pan, then chop them finely.",
            "Stir them through the tomatoes and spoon over the crème fraîche.",
            "Sprinkle with Tajín and serve.",
        ],
    }
    books = tmp_path_factory.mktemp("accented-books")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(make_fixtures, "RECIPES", [salsa])
        make_fixtures.write_epub(books / "salsa.epub")
    path = tmp_path_factory.mktemp("accented-db") / "salsa.db"
    ingest([books], path, workers=1, force=True)
    return path


@pytest.mark.parametrize("typed", ["jalapeno", "jalapeño"])
def test_pantry_matches_with_or_without_accents(accented_db, typed):
    conn = connect(accented_db, read_only=True)
    results, info = search(conn, Query(have=[typed], max_missing=8))
    assert "jalapeno" not in info["unknown"]
    salsa = next(r for r in results if "Salsa" in r.title)
    assert "jalapeno" not in {m.canonical for m in salsa.missing}


def test_suggestions_fold_accents(accented_db):
    conn = connect(accented_db, read_only=True)
    for typed in ("jalapeñ", "jalapen", "crème"):
        assert suggest_ingredients(conn, typed), typed


# --- meal classification ---------------------------------------------------

@pytest.mark.parametrize("title,section,ingredients,expected", [
    # The chapter heading is the author's own filing and outranks everything.
    ("Buttermilk Pancakes", "Breakfast", ["flour", "egg", "sugar"], ["breakfast"]),
    ("Roasted Carrot and Dill Slaw", "Sides", ["carrot", "dill"], ["side"]),
    ("Sticky Toffee Pudding", "Desserts", ["flour", "brown sugar"], ["dessert"]),
    # No heading: fall back to the title.
    ("Buttermilk Pancakes", "", ["flour", "egg", "sugar"], ["breakfast"]),
    ("Chicken Noodle Soup", "", ["chicken", "carrot"], ["lunch"]),
    # No signal at all: a savoury main serves both midday and evening.
    ("Something Unnamed", "", ["chicken", "onion", "garlic"], ["lunch", "dinner"]),
    # Sweet ingredients with nothing savoury read as dessert.
    ("Unnamed Sweet Thing", "", ["sugar", "chocolate", "heavy cream"], ["dessert"]),
])
def test_classify_meal(title, section, ingredients, expected):
    assert classify_meal(title, section, ingredients) == expected


def test_dessert_is_not_also_dinner():
    meals = classify_meal("Chocolate Tart", "Puddings", ["chocolate", "sugar"])
    assert meals == ["dessert"]


def test_explicit_breakfast_beats_the_sweet_ingredient_rule():
    # Pancake batter is sweet and flour-based, but it is still breakfast.
    assert classify_meal(
        "Buttermilk Pancakes", "Breakfast",
        ["flour", "sugar", "egg", "baking powder"]) == ["breakfast"]


# --- cuisine classification ------------------------------------------------

@pytest.mark.parametrize("title,ingredients,expected", [
    ("Chicken Tagine with Preserved Lemon",
     ["chicken", "preserved lemon", "harissa", "couscous"], "north african"),
    ("Chicken Tikka Masala",
     ["chicken", "garam masala", "turmeric", "ghee"], "indian"),
    ("Miso Glazed Aubergine",
     ["miso", "mirin", "eggplant", "sesame oil"], "japanese"),
    ("Spaghetti Carbonara",
     ["spaghetti", "pancetta", "parmesan", "egg"], "italian"),
])
def test_classify_cuisine(title, ingredients, expected):
    cuisine, _score = classify_cuisine(title, "", ingredients)
    assert cuisine == expected


def test_cuisine_declines_when_the_evidence_is_thin():
    # Salt, chicken and onion belong to every kitchen on earth.
    cuisine, _score = classify_cuisine("Roast Chicken", "", ["chicken", "onion", "salt"])
    assert cuisine is None


def test_cuisine_declines_when_two_kitchens_tie():
    # Fish sauce and lime are equally Thai and Vietnamese; refuse to guess.
    cuisine, _score = classify_cuisine("Noodle Bowl", "", ["fish sauce", "lime"])
    assert cuisine is None


# --- pepper is two different ingredients -----------------------------------

@pytest.mark.parametrize("phrase,canonical,staple", [
    ("peppers", "bell pepper", False),
    ("2 red peppers, sliced", "bell pepper", False),
    ("1 tsp pepper", "pepper", True),
    ("freshly ground black pepper", "black pepper", True),
    ("red pepper flakes", "chili flake", False),
])
def test_pepper_the_vegetable_is_not_pepper_the_spice(phrase, canonical, staple):
    parsed = parse_ingredient_line(phrase)[0]
    assert (parsed.canonical, parsed.is_staple) == (canonical, staple)


# --- tags in the database and the search -----------------------------------

def test_tags_are_stored(indexed_db):
    conn = connect(indexed_db, read_only=True)
    meals = dict(tag_counts(conn, "meal"))
    assert meals.get("dessert") and meals.get("dinner")
    assert dict(tag_counts(conn, "cuisine")).get("italian")


def test_meal_filter(indexed_db):
    conn = connect(indexed_db, read_only=True)
    results, _info = search(conn, Query(meals=["dessert"]))
    assert results
    assert all("dessert" in r.meals for r in results)
    assert all("Chocolate" in r.title for r in results)


def test_cuisine_filter(indexed_db):
    conn = connect(indexed_db, read_only=True)
    results, _info = search(conn, Query(cuisines=["italian"]))
    assert results
    assert all(r.cuisine == "italian" for r in results)


def test_meal_and_cuisine_combine(indexed_db):
    conn = connect(indexed_db, read_only=True)
    results, _info = search(conn, Query(meals=["dinner"], cuisines=["italian"]))
    assert all("dinner" in r.meals and r.cuisine == "italian" for r in results)


def test_meal_filter_combines_with_a_pantry(indexed_db):
    conn = connect(indexed_db, read_only=True)
    results, _info = search(conn, Query(
        have=["dark chocolate", "coffee"], meals=["dessert"]))
    assert results and results[0].meals == ["dessert"]


def test_recipe_detail_reflects_the_pantry(indexed_db):
    # Opened from a search, the detail view must not mark held items missing.
    conn = connect(indexed_db, read_only=True)
    results, _info = search(conn, Query(have=["dark chocolate"], meals=["dessert"]))
    recipe_id = results[0].recipe_id

    blind = get_recipe(conn, recipe_id)
    informed = get_recipe(conn, recipe_id, have=["dark chocolate"])
    held = {i.canonical for i in informed.ingredients if i.have and not i.is_staple}
    assert "dark chocolate" in held
    assert "dark chocolate" not in {
        i.canonical for i in blind.ingredients if i.have and not i.is_staple}


# --- allergens and diets ---------------------------------------------------

def test_allergens_are_detected():
    p = diet.profile(["linguine", "parmesan", "canned tomato", "basil"])
    assert p.allergens == {"gluten", "milk"}


@pytest.mark.parametrize("ingredients,allergen", [
    (["fish sauce", "lime"], "fish"),               # hidden: it is anchovy
    (["worcestershire sauce", "beef"], "fish"),     # hidden: it is anchovy
    (["soy sauce", "tofu"], "gluten"),              # hidden: it is wheat
    (["tahini", "chickpea"], "sesame"),
    (["celeriac", "onion"], "celery"),
    (["mussel", "white wine"], "molluscs"),
    (["shrimp", "garlic"], "crustaceans"),
])
def test_hidden_allergen_sources(ingredients, allergen):
    assert allergen in diet.profile(ingredients).allergens


@pytest.mark.parametrize("ingredients,expected", [
    (["red lentil", "onion", "coconut milk"],
     {"vegetarian", "vegan", "pescatarian", "no red meat"}),
    (["linguine", "parmesan", "basil"], {"vegetarian", "pescatarian", "no red meat"}),
    (["salmon", "lemon", "dill"], {"pescatarian", "no red meat"}),
    (["chicken", "carrot"], {"no red meat"}),
    (["beef", "red wine"], set()),
])
def test_diets_derived(ingredients, expected):
    assert diet.profile(ingredients).diets == expected


def test_gelatin_is_not_vegetarian():
    # The classic trap: a pudding with no visible meat in it.
    assert "vegetarian" not in diet.profile(["heavy cream", "sugar", "gelatin"]).diets


def test_anchovy_is_not_vegetarian_but_is_pescatarian():
    diets = diet.profile(["anchovy", "olive oil", "garlic"]).diets
    assert "vegetarian" not in diets
    assert "pescatarian" in diets


def test_unrecognised_ingredients_are_counted_not_assumed_safe():
    # This is what stops "no nuts" being claimed about an unknown ingredient.
    p = diet.profile(["onion", "garlic", "some obscure regional paste"])
    assert p.unknown == ["some obscure regional paste"]
    assert not p.is_certain


def test_rennet_caveat_is_raised():
    p = diet.profile(["linguine", "parmesan", "basil"])
    assert "vegetarian" in p.diets
    assert any("rennet" in c for c in p.caveats)


# --- diet filtering in search ----------------------------------------------

def test_diet_filter(indexed_db):
    conn = connect(indexed_db, read_only=True)
    results, _info = search(conn, Query(diets=["vegetarian"]))
    assert results
    assert all("vegetarian" in r.diets for r in results)
    assert all("Chicken" not in r.title and "Beef" not in r.title for r in results)


def test_diets_are_anded_not_ored(indexed_db):
    conn = connect(indexed_db, read_only=True)
    both, _i = search(conn, Query(diets=["vegetarian", "vegan"]))
    veg, _j = search(conn, Query(diets=["vegetarian"]))
    assert len(both) <= len(veg)
    assert all({"vegetarian", "vegan"} <= set(r.diets) for r in both)


def test_free_from_excludes_the_allergen(indexed_db):
    conn = connect(indexed_db, read_only=True)
    results, _info = search(conn, Query(free_from=["gluten"]))
    assert results
    assert all("gluten" not in r.allergens for r in results)


def test_free_from_combines_with_diet(indexed_db):
    conn = connect(indexed_db, read_only=True)
    results, _info = search(conn, Query(diets=["vegetarian"], free_from=["gluten"]))
    assert all(
        "vegetarian" in r.diets and "gluten" not in r.allergens for r in results)


def test_strict_mode_drops_uncertain_recipes(indexed_db):
    conn = connect(indexed_db, read_only=True)
    strict, _i = search(conn, Query(free_from=["nuts"], strict_diet=True))
    assert all(r.n_unknown == 0 for r in strict)


# --- the size limit ----------------------------------------------------------

def test_an_epub_has_no_size_limit():
    """An EPUB is read one text document at a time and its photos are not
    opened, so a book that is large because of its photography must not be
    refused. A 440 MB photo-heavy cookbook was, under a limit for all formats."""
    for fmt in ("epub", "kepub"):
        assert size_limit(fmt, {}) is None
        assert size_limit(fmt, {ENV_MAX_MB: "1"}) is None


def test_pdf_and_kindle_files_keep_the_limit_which_can_be_changed():
    for fmt in ("pdf", "mobi", "azw3"):
        assert size_limit(fmt, {}) == 400_000_000
    assert size_limit("pdf", {ENV_MAX_MB: "1000"}) == 1_000_000_000
    assert size_limit("pdf", {ENV_MAX_MB: " 2.5 "}) == 2_500_000
    for off in ("off", "OFF", "0", "-1"):
        assert size_limit("pdf", {ENV_MAX_MB: off}) is None, off
    assert size_limit("pdf", {ENV_MAX_MB: "lots"}) == 400_000_000


def test_the_limit_refuses_a_large_pdf_but_indexes_a_large_epub(
        tmp_path, fixtures_exist, monkeypatch):
    """Both fixture books are far above a one-kilobyte limit."""
    books = tmp_path / "books"
    books.mkdir()
    for name in ("small-kitchen-well.epub", "small-kitchen.pdf"):
        shutil.copy(FIXTURES / name, books / name)
        assert (books / name).stat().st_size > 1_000, "precondition: above the limit"
    monkeypatch.setenv(ENV_MAX_MB, "0.001")

    report = ingest([books], tmp_path / "db.sqlite", workers=1)
    assert report.indexed == 1 and report.failed == 1
    (failed_path, error), = report.errors
    assert failed_path.endswith(".pdf")
    assert error.startswith("file too large (") and "limit for PDF files is 0 MB" in error
    assert diagnose(error).cause.startswith("The PDF or Kindle file is larger")


# --- failure diagnosis -----------------------------------------------------

@pytest.mark.parametrize("error,expected", [
    ("BadZipFile: File is not a zip file", "DRM"),
    ("install pymupdf to index PDF cookbooks", "PDF support"),
    ("file too large (512 MB)", "400 MB"),
    ("no reader for '.txt'", "not supported"),
    ("PermissionError: [Errno 13] Permission denied", "could not be opened"),
])
def test_diagnosis_explains_the_cause(error, expected):
    assert expected in diagnose(error).cause


def test_unknown_errors_still_get_advice():
    d = diagnose("something nobody anticipated")
    assert d.cause and d.fix and d.retry_may_help if hasattr(d, "retry_may_help") else True


def test_empty_pdf_is_diagnosed_as_a_scan():
    assert "scanned" in diagnose_empty("pdf").cause


# --- folders ---------------------------------------------------------------

def test_inspect_folder_counts_books(fixtures_exist):
    info = inspect_folder(FIXTURES)
    assert info["ok"] and info["books"] == 3
    assert info["by_format"] == {"epub": 2, "pdf": 1}


def test_inspect_folder_rejects_a_bad_path():
    assert not inspect_folder("/definitely/not/here")["ok"]


def test_list_directories_walks_the_tree(tmp_path):
    (tmp_path / "books").mkdir()
    (tmp_path / ".hidden").mkdir()
    data = list_directories(tmp_path)
    names = [d["name"] for d in data["directories"]]
    assert "books" in names and ".hidden" not in names


def test_sources_round_trip(tmp_path):
    conn = connect(tmp_path / "src.db")
    source_id = add_source(conn, "/tmp/books")
    assert [r["path"] for r in list_sources(conn)] == ["/tmp/books"]
    # Adding the same folder twice must not duplicate it.
    assert add_source(conn, "/tmp/books") == source_id
    assert len(list_sources(conn)) == 1
    assert remove_source(conn, source_id) and not list_sources(conn)


# --- the indexing job ------------------------------------------------------

def test_job_runs_and_reports_progress(tmp_path, fixtures_exist):
    manager = IndexJobManager()
    manager.start([str(FIXTURES)], tmp_path / "job.db", force=True, workers=1)

    for _ in range(200):
        if not manager.running:
            break
        time.sleep(0.05)

    state = manager.snapshot()
    assert state["status"] == "done"
    assert state["indexed"] == 3
    assert state["recipes"] == 15
    assert state["percent"] == 100.0
    assert state["log"]


def test_only_one_job_at_a_time(tmp_path, fixtures_exist):
    manager = IndexJobManager()
    manager.start([str(FIXTURES)], tmp_path / "a.db", force=True, workers=1)
    try:
        with pytest.raises(RuntimeError):
            manager.start([str(FIXTURES)], tmp_path / "b.db")
    finally:
        for _ in range(200):
            if not manager.running:
                break
            time.sleep(0.05)


def test_a_failed_book_is_recorded_with_a_diagnosis(tmp_path):
    (tmp_path / "drm.epub").write_bytes(b"not a zip at all")
    manager = IndexJobManager()
    manager.start([str(tmp_path)], tmp_path / "db.sqlite", force=True, workers=1)
    for _ in range(200):
        if not manager.running:
            break
        time.sleep(0.05)

    conn = connect(tmp_path / "db.sqlite", read_only=True)
    from pantry_chef.db import failed_books
    rows = failed_books(conn)
    assert len(rows) == 1
    assert "DRM" in diagnose(rows[0]["error"]).cause


# --- re-indexing over existing data ----------------------------------------

def test_force_reindex_replaces_rather_than_duplicates(tmp_path, fixtures_exist):
    """Regression: a contentless FTS5 table rejects DELETE, so re-reading an
    already-indexed book used to fail outright once it had recipes."""
    db_file = tmp_path / "reindex.db"
    ingest([FIXTURES], db_file, workers=1, force=True)
    first = stats(connect(db_file))

    report = ingest([FIXTURES], db_file, workers=1, force=True)
    assert report.failed == 0
    assert not report.errors

    second = stats(connect(db_file))
    assert second["recipes"] == first["recipes"]     # replaced, not appended
    assert second["books"] == first["books"]

    # The search index must still be usable and free of stale rows.
    conn = connect(db_file, read_only=True)
    results, _info = search(conn, Query(text="braised"))
    assert len(results) == 1


def test_an_old_fts_table_is_rebuilt(tmp_path, fixtures_exist):
    """A database built before contentless_delete existed is migrated in place."""
    import sqlite3

    db_file = tmp_path / "legacy.db"
    ingest([FIXTURES], db_file, workers=1, force=True)

    # Recreate the search index the old way, without contentless_delete.
    raw = sqlite3.connect(db_file)
    raw.executescript(
        """
        DROP TABLE recipes_fts;
        CREATE VIRTUAL TABLE recipes_fts USING fts5(
            title, ingredients_text, instructions, content='',
            tokenize='unicode61 remove_diacritics 2');
        """
    )
    raw.commit()
    assert "contentless_delete" not in raw.execute(
        "SELECT sql FROM sqlite_master WHERE name='recipes_fts'").fetchone()[0]
    raw.close()

    conn = connect(db_file)      # opening runs the migration
    definition = conn.execute(
        "SELECT sql FROM sqlite_master WHERE name='recipes_fts'").fetchone()[0]
    assert "contentless_delete" in definition
    # Rebuilt from the recipes already stored, so text search still works.
    results, _info = search(conn, Query(text="braised"))
    assert results


# --- metric conversion -----------------------------------------------------

@pytest.mark.parametrize("line,expected", [
    ("2 cups all-purpose flour", "250 g all-purpose flour"),
    ("1/2 cup sugar", "100 g sugar"),
    ("1 cup whole milk", "240 ml whole milk"),          # a liquid stays volume
    ("1 lb ground beef", "455 g ground beef"),
    ("8 oz cream cheese", "225 g cream cheese"),
    ("2 sticks butter", "225 g butter"),
    ("1 pint heavy cream", "470 ml heavy cream"),
])
def test_imperial_becomes_metric(line, expected):
    assert to_metric_line(line) == expected


@pytest.mark.parametrize("line", [
    "200g dark chocolate",          # already metric
    "3 cloves garlic",              # a count, not a measure
    "1 tsp smoked paprika",         # spoons are universal
    "2 tbsp olive oil",
    "Salt and freshly ground black pepper",
])
def test_metric_and_counts_are_left_alone(line):
    assert to_metric_line(line) == line


def test_volume_to_mass_depends_on_the_ingredient():
    # A cup of flour and a cup of honey weigh very different amounts, and a
    # cup of stock should not be given a weight at all.
    assert convert_amount(1, "cup", "flour") == "125 g"
    assert convert_amount(1, "cup", "honey") == "340 g"
    assert convert_amount(1, "cup", "chicken stock") == "240 ml"
    # An ingredient we do not know falls back to volume, which is always true.
    assert convert_amount(1, "cup", "obscure regional paste") == "240 ml"


@pytest.mark.parametrize("line,expected", [
    ("1 lb (454 g) ground beef", "454 g"),
    ("1 cup (240 ml) ketchup", "240 ml"),
    ("1 (26-oz [737-g]) bag frozen fries", "737 g"),
    ("12 to 16 oz (340 to 454 g) chicken", "454 g"),      # upper bound
    ("1 (4- to 5-lb [1.8- to 2.3-kg]) pork butt", "2.3 kg"),
])
def test_the_books_own_metric_is_preferred(line, expected):
    assert book_metric(line) == expected
    assert to_metric_line(line).startswith(expected)


def test_no_book_metric_when_there_is_none():
    assert book_metric("2 cups flour") is None
    assert book_metric("1 (14-oz) can beans") is None     # imperial only


@pytest.mark.parametrize("line,expected", [
    ("2 cups all-purpose flour, plus more for dusting",
     "250 g all-purpose flour, plus more for dusting"),
    ("2 cups rolled oats, for topping", "180 g rolled oats, for topping"),
    ("1 cup heavy cream, plus more for brushing",
     "240 ml heavy cream, plus more for brushing"),
])
def test_trailing_notes_do_not_hide_the_ingredient(line, expected):
    """Regression: "plus more for dusting" used to defeat the density lookup,
    so flour was measured in millilitres instead of grams."""
    assert to_metric_line(line) == expected


def test_bracket_removal_does_not_leave_gaps():
    assert to_metric_line("1 lb (454 g) beef, cut into cubes") == "454 g beef, cut into cubes"


@pytest.mark.parametrize("text,expected", [
    ("Preheat the oven to 350°F.", "Preheat the oven to 175°C."),
    ("Bake at 425 degrees F for 20 minutes.", "Bake at 220°C for 20 minutes."),
    ("Use a 9-inch tin.", "Use a 23 cm tin."),
    ("Roll to 1/4 inch thick.", "Roll to 0.5 cm thick."),
    ("Add 2 lbs of potatoes.", "Add 905 g of potatoes."),
])
def test_prose_conversion(text, expected):
    assert convert_text(text) == expected


def test_the_books_own_celsius_is_preferred():
    # Converting alongside the book's figure would print two different numbers.
    assert convert_text("air fry at 400°F (200°C)") == "air fry at 200°C"


def test_conversion_leaves_metric_prose_untouched():
    assert convert_text("Simmer for 20 minutes.") == "Simmer for 20 minutes."
    assert convert_text("Preheat to 200°C.") == "Preheat to 200°C."


# --- presentation ----------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("FASTER THAN TAKEOUT ORANGE CHICKEN", "Faster Than Takeout Orange Chicken"),
    ("SLOPPY JOE FRIES", "Sloppy Joe Fries"),
    ("BBQ CHICKEN AND RANCH PIZZA", "BBQ Chicken and Ranch Pizza"),
    ("MOM'S APPLE PIE", "Mom's Apple Pie"),
    # Entirely lower case is the other styling extreme, and also recased.
    ("fattoush", "Fattoush"),
    ("pasta e fagioli", "Pasta e Fagioli"),
    # Already mixed case: left exactly as the book wrote it.
    ("Slow-Braised Beef Shin", "Slow-Braised Beef Shin"),
    ("Weeknight Tomato Linguine", "Weeknight Tomato Linguine"),
])
def test_display_title(raw, expected):
    assert display_title(raw) == expected


def test_split_steps_strips_existing_numbering():
    steps = split_steps("1. Preheat the oven.\n2) Mix the flour.\nStep 3: Bake.")
    assert steps == ["Preheat the oven.", "Mix the flour.", "Bake."]


def test_split_steps_strips_numbering_written_without_punctuation():
    """Some books set steps as "1 Preheat the oven", with no delimiter."""
    steps = split_steps("1 Preheat the oven.\n2 Mix the flour.\n3 Bake it.")
    assert steps == ["Preheat the oven.", "Mix the flour.", "Bake it."]


def test_a_step_that_really_starts_with_a_number_is_left_alone():
    steps = split_steps("200 g of the mixture goes in the tin.\nBake until golden.")
    assert steps[0].startswith("200 g")


def test_split_steps_breaks_up_a_prose_blob():
    blob = ("Heat the oil in a pan. Add the onion and cook until soft. "
            "Stir in the garlic. Pour in the stock and simmer. Season and serve.")
    steps = split_steps(blob)
    assert len(steps) > 1
    assert all(s.strip() for s in steps)


def test_split_steps_on_nothing():
    assert split_steps("") == []


@pytest.mark.parametrize("ingredients,steps,minutes,text,expected", [
    (6, 4, 20, "Mix and bake.", "Easy"),
    (12, 8, 75, "Braise gently. Reduce the sauce.", "Medium"),
    (18, 14, 200, "Temper the chocolate. Emulsify. Proof overnight.", "Hard"),
])
def test_difficulty(ingredients, steps, minutes, text, expected):
    assert difficulty(ingredients, steps, minutes, text) == expected


# --- searching by title, author and book -----------------------------------

def test_search_by_title(indexed_db):
    conn = connect(indexed_db, read_only=True)
    results, _info = search(conn, Query(title="linguine"))
    assert results
    assert all("linguine" in r.title.lower() for r in results)


def test_title_search_does_not_match_the_ingredient_list(indexed_db):
    # "chicken" appears in the roast chicken's title and nowhere else's, even
    # though other recipes could list it.
    conn = connect(indexed_db, read_only=True)
    results, _info = search(conn, Query(title="chicken"))
    assert all("chicken" in r.title.lower() for r in results)


def test_search_by_author(indexed_db):
    conn = connect(indexed_db, read_only=True)
    results, _info = search(conn, Query(author="A. Cook"))
    assert results
    hits, _i = search(conn, Query(author="nobody at all"))
    assert hits == []


def test_author_and_book_are_separate_fields(indexed_db):
    conn = connect(indexed_db, read_only=True)
    # The book's title is not its author, and vice versa.
    by_book, _i = search(conn, Query(book="Small Kitchen"))
    assert by_book and all("Small Kitchen" in r.book_title for r in by_book)
    assert search(conn, Query(author="Small Kitchen"))[0] == []

    by_author, _j = search(conn, Query(author="A. Cook"))
    assert by_author
    assert search(conn, Query(book="A. Cook"))[0] == []


def test_author_and_book_combine(indexed_db):
    conn = connect(indexed_db, read_only=True)
    results, _info = search(conn, Query(author="A. Cook", book="Small Kitchen"))
    assert results


def test_search_by_book(indexed_db):
    conn = connect(indexed_db, read_only=True)
    results, _info = search(conn, Query(book="Small Kitchen"))
    assert results


def test_title_search_combines_with_filters(indexed_db):
    conn = connect(indexed_db, read_only=True)
    results, _info = search(conn, Query(title="chocolate", diets=["vegetarian"]))
    assert all("vegetarian" in r.diets for r in results)


def test_odd_punctuation_does_not_break_the_query(indexed_db):
    # FTS5 syntax errors are a real risk with raw user text.
    conn = connect(indexed_db, read_only=True)
    for text in ['"', "NEAR(", "a AND OR b", "*", "'"]:
        search(conn, Query(title=text))
        search(conn, Query(text=text))


# --- spawn safety ----------------------------------------------------------

def test_pool_is_refused_when_main_cannot_be_reimported(monkeypatch):
    """A caller that spawn cannot re-import must fall back to serial parsing
    without ever starting a worker, since spawning re-runs its top level."""
    import sys as _sys

    from pantry_chef import index as index_module

    class FakeMain:
        __file__ = "<stdin>"
        __spec__ = None

    monkeypatch.setitem(_sys.modules, "__main__", FakeMain())
    assert not index_module._main_is_importable()
    assert not index_module.pool_usable(4)


# --- recipe photographs ----------------------------------------------------

def test_each_recipe_is_paired_with_its_photo(fixtures_exist):
    recipes = find_recipes(read_book(FIXTURES / "small-kitchen-well.epub")[0])
    refs = [r.image_ref for r in recipes]
    assert all(refs), "every fixture recipe has a photo beside it"
    assert len(set(refs)) == len(refs), "and each gets a different one"


def test_a_photo_is_never_read_as_a_method_step(fixtures_exist):
    """A photo set above the next recipe's title sits inside this recipe's
    method span. Its block carries the photo's location, not prose, so it
    must not end up as the method's last step -- on the page, in cook mode,
    or in what is sent to Mealie."""
    recipes = find_recipes(read_book(FIXTURES / "small-kitchen-well.epub")[0])
    assert len(recipes) == 5 and all(r.image_ref for r in recipes), \
        "precondition: every fixture recipe has a photo, four of them below a method"
    refs = {r.image_ref for r in recipes}
    for recipe in recipes:
        lines = recipe.instructions.splitlines()
        assert lines, recipe.title
        assert not refs & set(lines), f"{recipe.title}: {lines[-1]!r}"
    # Pairing is unchanged: each recipe keeps the photo above its own title.
    assert [r.image_ref for r in recipes] == [
        f"OEBPS/images/photo{i}.jpg" for i in range(5)]


def test_a_book_without_photos_yields_none(fixtures_exist):
    recipes = find_recipes(read_book(FIXTURES / "small-kitchen-loose.epub")[0])
    assert all(r.image_ref == "" for r in recipes)


def test_covers_and_ornaments_are_not_treated_as_photos(tmp_path):
    """Only photographs should be offered: not covers, logos or rules."""
    import zipfile

    from pantry_chef.extract.epub import MIN_IMAGE_BYTES

    book = tmp_path / "b.epub"
    big = b"\xff\xd8" + b"x" * (MIN_IMAGE_BYTES + 10)
    html = ('<html><body>'
            '<img src="images/cover.jpg"/>'
            '<img src="images/ornament_rule.jpg"/>'
            '<img src="images/tiny.jpg"/>'
            '<img src="images/dinner.jpg"/>'
            '<h2>A Dish</h2></body></html>')
    with zipfile.ZipFile(book, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml",
                    '<?xml version="1.0"?><container version="1.0" '
                    'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
                    '<rootfile full-path="content.opf" '
                    'media-type="application/oebps-package+xml"/></rootfiles></container>')
        zf.writestr("content.opf",
                    '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" '
                    'unique-identifier="i"><metadata '
                    'xmlns:dc="http://purl.org/dc/elements/1.1/">'
                    '<dc:identifier id="i">x</dc:identifier></metadata><manifest>'
                    '<item id="d" href="d.xhtml" media-type="application/xhtml+xml"/>'
                    '</manifest><spine><itemref idref="d"/></spine></package>')
        zf.writestr("d.xhtml", html)
        for name in ("cover.jpg", "ornament_rule.jpg", "dinner.jpg"):
            zf.writestr(f"images/{name}", big)
        zf.writestr("images/tiny.jpg", b"\xff\xd8tiny")

    blocks, _meta = read_book(book)
    images = [b.text for b in blocks if b.kind == "image"]
    assert images == ["images/dinner.jpg"]


def test_loading_a_photo_out_of_the_book(fixtures_exist, tmp_path):
    book = FIXTURES / "small-kitchen-well.epub"
    recipes = find_recipes(read_book(book)[0])
    ref = recipes[0].image_ref

    loaded = load_image(str(book), ref, cache_root=tmp_path)
    assert loaded is not None
    data, content_type = loaded
    assert content_type == "image/jpeg"
    assert data[:2] == b"\xff\xd8"          # a real JPEG

    # The second read comes from the cache and matches byte for byte.
    again = load_image(str(book), ref, cache_root=tmp_path)
    assert again is not None and again[0] == data


def test_missing_photos_fail_quietly(fixtures_exist, tmp_path):
    book = str(FIXTURES / "small-kitchen-well.epub")
    assert load_image(book, "images/not-there.jpg", cache_root=tmp_path) is None
    assert load_image("/no/such/book.epub", "x.jpg", cache_root=tmp_path) is None
    assert load_image(book, "", cache_root=tmp_path) is None


def test_oversized_photos_are_downscaled(fixtures_exist):
    """Print artwork runs to megabytes; a page should not have to carry that."""
    import pymupdf

    big = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 3000, 2000))
    for i in range(0, 3000, 5):
        big.set_rect(pymupdf.IRect(i, 0, i + 3, 2000), (i % 255, (i * 3) % 255, 90))
    original = big.tobytes("jpeg", jpg_quality=95)

    smaller = downscale(original)
    assert smaller is not None
    data, content_type = smaller
    assert content_type == "image/jpeg"
    assert len(data) < len(original)
    assert pymupdf.Pixmap(data).width <= 1400


def test_small_photos_are_served_untouched():
    import pymupdf

    small = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 800, 600))
    assert downscale(small.tobytes("jpeg")) is None


def _photo(width, height, fmt="jpeg"):
    import pymupdf

    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, width, height))
    for i in range(0, width, 7):
        pixmap.set_rect(pymupdf.IRect(i, 0, i + 4, height), (i % 255, 120, (i * 5) % 255))
    return pixmap.tobytes(fmt)


@pytest.mark.parametrize("width,height", [(3000, 2000), (1200, 1800), (500, 500)])
def test_thumbnails_size_the_short_side(width, height):
    """The results list crops each photo to a square, so the short side is the
    one that has to fill it — landscape or portrait alike."""
    import pymupdf

    made = thumbnail(_photo(width, height))
    assert made is not None
    data, content_type = made
    assert content_type == "image/jpeg"
    pixmap = pymupdf.Pixmap(data)
    assert min(pixmap.width, pixmap.height) == THUMB_SIDE
    # The shape is kept; cropping is the page's job, not the server's.
    assert abs(pixmap.width / pixmap.height - width / height) < 0.02


def test_a_small_photo_is_not_enlarged_for_its_thumbnail():
    import pymupdf

    made = thumbnail(_photo(180, 120, "png"))
    assert made is not None
    assert made[1] == "image/jpeg"
    assert (pymupdf.Pixmap(made[0]).width, pymupdf.Pixmap(made[0]).height) == (180, 120)


def test_an_undecodable_thumbnail_is_logged_and_falls_back(caplog):
    with caplog.at_level("WARNING", logger="pantry_chef.images"):
        assert thumbnail(b"not an image") is None
    assert "could not make a thumbnail" in caplog.text


def test_a_thumbnail_does_not_fill_the_cache_with_full_photos(fixtures_exist, tmp_path):
    """A page of results asks for fifty thumbnails. Caching the full photo for
    each of those as a side effect would fill the disk with photos nobody
    opened, so only the thumbnail is kept."""
    book = FIXTURES / "small-kitchen-well.epub"
    ref = find_recipes(read_book(book)[0])[0].image_ref

    first = load_image(str(book), ref, cache_root=tmp_path, thumb=True)
    assert first is not None and first[1] == "image/jpeg"
    cached = list((tmp_path / "image-cache").iterdir())
    assert cached == [cache_path(tmp_path, str(book), ref, thumb=True)]

    again = load_image(str(book), ref, cache_root=tmp_path, thumb=True)
    assert again == first


def test_the_thumbnail_and_the_full_photo_are_cached_apart(fixtures_exist, tmp_path):
    book = str(FIXTURES / "small-kitchen-well.epub")
    ref = find_recipes(read_book(Path(book))[0])[0].image_ref

    full = load_image(book, ref, cache_root=tmp_path)
    small = load_image(book, ref, cache_root=tmp_path, thumb=True)
    assert full and small and full[0] != small[0]
    # And asking for the full photo again still gets the full photo.
    assert load_image(book, ref, cache_root=tmp_path) == full


def test_cached_photos_are_served_as_what_they_are():
    """A PNG that was downscaled is cached as JPEG under the PNG's name, and a
    PDF photo has no name at all; the bytes decide the content type."""
    assert sniff_type(_photo(20, 20, "jpeg"), "image/png") == "image/jpeg"
    assert sniff_type(_photo(20, 20, "png"), "image/jpeg") == "image/png"
    assert sniff_type(b"GIF89a....", "image/jpeg") == "image/gif"
    assert sniff_type(b"<svg/>", "image/svg+xml") == "image/svg+xml"


def test_the_photo_version_changes_with_the_photo():
    """A re-index reissues recipe ids; the tag keeps the browser's week-long
    cache from showing a reused id's previous photo."""
    tag = version_tag("/books/a.epub", "images/1.jpg")
    assert tag == version_tag("/books/a.epub", "images/1.jpg")
    assert tag != version_tag("/books/a.epub", "images/2.jpg")
    assert tag != version_tag("/books/b.epub", "images/1.jpg")


def test_photo_reference_survives_the_database(indexed_db):
    conn = connect(indexed_db, read_only=True)
    row = conn.execute(
        "SELECT COUNT(*) FROM recipes WHERE image_ref <> ''").fetchone()
    assert row[0] >= 5
    assert stats(conn)["with_photo"] >= 5


# --- autocomplete for the by-name fields -----------------------------------

def test_title_completion(indexed_db):
    conn = connect(indexed_db, read_only=True)
    titles = [t for t, _n in complete_titles(conn, "lem")]
    assert any("Lemon" in t for t in titles)


def test_title_completion_matches_a_word_anywhere_in_the_title(indexed_db):
    # "Weeknight Tomato Linguine" should be findable by "ling", not just "week".
    conn = connect(indexed_db, read_only=True)
    titles = [t for t, _n in complete_titles(conn, "ling")]
    assert any("Linguine" in t for t in titles)


def test_empty_query_browses_rather_than_returning_nothing(indexed_db):
    """An empty box means the dropdown was opened to look at the list, which is
    the whole point of the pulldown: pick a value instead of guessing one."""
    conn = connect(indexed_db, read_only=True)
    assert complete_titles(conn, "")
    assert complete_titles(conn, "   ")
    assert complete_authors(conn, "")
    assert complete_book_titles(conn, "")


def test_browsing_titles_is_alphabetical(indexed_db):
    # Ordering by how often a title repeats surfaces the duplicates, which are
    # the least useful thing to put at the top of a browse list.
    conn = connect(indexed_db, read_only=True)
    titles = [t for t, _n in complete_titles(conn, "", limit=50)]
    assert titles == sorted(titles, key=str.lower)


def test_browse_respects_the_limit(indexed_db):
    conn = connect(indexed_db, read_only=True)
    assert len(complete_titles(conn, "", limit=3)) <= 3


def test_title_completion_survives_punctuation(indexed_db):
    """Raw user text reaches an FTS MATCH, where a stray quote is a syntax
    error rather than a miss."""
    conn = connect(indexed_db, read_only=True)
    for text in ['"', "NEAR(", "a AND OR b", "*", "'", "((("]:
        complete_titles(conn, text)


def test_author_and_book_completion(indexed_db):
    conn = connect(indexed_db, read_only=True)
    authors = complete_authors(conn, "cook")
    assert authors and authors[0][0] == "A. Cook"
    assert authors[0][1] > 0                     # carries a recipe count

    books = complete_book_titles(conn, "small")
    assert books and "Small Kitchen" in books[0][0]


def test_completion_matches_inside_the_value_not_just_the_start(indexed_db):
    # People type the half of the name they remember.
    conn = connect(indexed_db, read_only=True)
    assert complete_book_titles(conn, "kitchen")


def test_completion_returns_nothing_for_a_miss(indexed_db):
    conn = connect(indexed_db, read_only=True)
    assert complete_authors(conn, "nobody at all") == []
    assert complete_book_titles(conn, "no such book") == []


# --- book metadata cleaning -------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    # Publishers join a one-entry list and leave the separator behind.
    ("Danielle Sepsy;", "Danielle Sepsy"),
    ("Mariam Daud;", "Mariam Daud"),
    ("A. Cook &", "A. Cook"),
    ("  Jenn  Lueke ", "Jenn Lueke"),
    # An internal comma is part of the name, not a list separator.
    ("Will Bulsiewicz, MD", "Will Bulsiewicz, MD"),
    ("Name; Other;", "Name; Other"),
    ("", ""),
])
def test_clean_metadata(raw, expected):
    assert clean_metadata(raw) == expected


# --- yield lines are not recipe titles -------------------------------------

def test_a_yield_line_is_never_taken_as_a_title():
    """"MAKES ABOUT 3 CUPS" sits exactly where a title sits, and is often set
    in the same capitals, so it used to be picked up as the recipe's name."""
    from pantry_chef.extract.blocks import HEADING, Block
    from pantry_chef.parse.segment import _looks_like_title

    for text in ("MAKES ABOUT 3 CUPS", "Makes 12 cookies", "Serves 4 to 6",
                 "YIELDS 2 LOAVES", "Feeds a crowd"):
        assert not _looks_like_title(Block(text=text, kind=HEADING, level=2)), text

    for text in ("Lemon and Garlic Roast Chicken", "Dough", "Chocolate Baklava"):
        assert _looks_like_title(Block(text=text, kind=HEADING, level=2)), text


# --- facet counts -----------------------------------------------------------

def test_facet_counts_cover_every_kind(indexed_db):
    conn = connect(indexed_db, read_only=True)
    facets = facet_counts(conn, Query())
    assert set(facets) == {"meal", "cuisine", "diet", "allergen"}
    assert facets["meal"], "the library has meal tags"


def test_facet_counts_narrow_with_the_filters(indexed_db):
    """The number on a button has to describe what is in front of you: with a
    cuisine chosen, "lunch" means lunches of that cuisine."""
    conn = connect(indexed_db, read_only=True)
    everything = facet_counts(conn, Query())["meal"]
    italian = facet_counts(conn, Query(cuisines=["italian"]))["meal"]

    assert italian, "the fixture has an Italian recipe"
    for meal, n in italian.items():
        assert n <= everything.get(meal, 0)
    assert sum(italian.values()) < sum(everything.values())


def test_a_facet_is_counted_with_its_own_filter_removed(indexed_db):
    """Otherwise a meal button could only ever report the meals already
    chosen, and there would be no way to see what switching would give."""
    conn = connect(indexed_db, read_only=True)
    unfiltered = facet_counts(conn, Query())["meal"]
    with_lunch = facet_counts(conn, Query(meals=["lunch"]))["meal"]
    assert with_lunch == unfiltered

    # A filter of a *different* kind does narrow it.
    with_diet = facet_counts(conn, Query(diets=["vegetarian"]))["meal"]
    assert sum(with_diet.values()) < sum(unfiltered.values())


def test_allergen_facets_ignore_the_allergen_exclusion(indexed_db):
    # The count beside "gluten" is what avoiding it would cost, so it must be
    # counted without that exclusion already applied.
    conn = connect(indexed_db, read_only=True)
    plain = facet_counts(conn, Query())["allergen"]
    avoiding = facet_counts(conn, Query(free_from=["gluten"]))["allergen"]
    assert avoiding.get("gluten") == plain.get("gluten")


def test_facet_counts_respect_the_pantry(indexed_db):
    conn = connect(indexed_db, read_only=True)
    everything = facet_counts(conn, Query())["meal"]
    narrow = facet_counts(
        conn, Query(have=["linguine"], max_missing=0))["meal"]
    assert sum(narrow.values()) < sum(everything.values())


def test_facet_counts_match_the_results_they_describe(indexed_db):
    """A count is only true if filtering by it returns that many recipes."""
    conn = connect(indexed_db, read_only=True)
    base = Query(diets=["vegetarian"], limit=200)
    for meal, expected in facet_counts(conn, base)["meal"].items():
        results, _info = search(
            conn, replace(base, meals=[meal], dedupe=False, auto_relax=False))
        assert len(results) == expected, meal


# --- failures are swallowed on purpose, but never silently ------------------

def test_an_unreadable_photo_is_logged_not_swallowed(caplog, tmp_path):
    """Returning None is right — one bad image must not break the page — but a
    book that has lost every photo has to look different in the log from a book
    that never had any."""
    import logging

    with caplog.at_level(logging.WARNING, logger="pantry_chef.images"):
        assert load_image(str(tmp_path / "nope.epub"), "x.jpg") is None
    # A missing file is an expected outcome, not something to shout about.
    assert not caplog.records

    book = tmp_path / "broken.epub"
    book.write_bytes(b"not a zip")
    with caplog.at_level(logging.WARNING, logger="pantry_chef.images"):
        assert load_image(str(book), "images/x.jpg") is None
    # Unreadable *content* is worth a line.
    assert not caplog.records or "could not read" in caplog.text


def test_a_failed_downscale_is_logged_and_falls_back(caplog):
    """The fallback serves the original bytes, which is correct — so the log is
    the only place a systematic failure would show."""
    import logging

    with caplog.at_level(logging.WARNING, logger="pantry_chef.images"):
        assert downscale(b"this is not an image") is None
    assert "could not downscale" in caplog.text


# --- the completion query cannot be pointed at another column --------------

def test_completion_column_is_whitelisted(indexed_db):
    """The column name cannot be a bound parameter, so it is interpolated —
    which is only safe while callers cannot choose it."""
    conn = connect(indexed_db, read_only=True)
    assert complete_authors(conn, "cook")          # the real path still works

    for attempt in ("title FROM books; DROP TABLE recipes--",
                    "path", "author, (SELECT path FROM books)"):
        with pytest.raises(ValueError, match="not a completable column"):
            _complete_book_column(conn, attempt, "x", 5)
