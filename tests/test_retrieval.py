"""Step 3 tests: schema filtering (table retrieval) with a real local embedding model.

First run downloads the model (~64 MB) into .cache/fastembed and embeds ~1,000 schema
documents for the scale test; later runs reuse .cache/embeddings.
"""
from __future__ import annotations

import yaml
import pytest

from tests.distractors import make_distractor_tables, with_distractors
from text2sql.prompt import PromptBuilder, PromptTooLarge, load_examples, load_semantic_layer
from text2sql.retrieval import (
    CachedEmbedder,
    FastEmbedEmbedder,
    FilterConfig,
    JoinGraph,
    SchemaFilter,
    build_documents,
    default_embedder,
)

RECALL = yaml.safe_load(open("config/table_recall_set.yaml"))
ALWAYS = FilterConfig(mode="always")


@pytest.fixture(scope="module")
def layer():
    return load_semantic_layer("config/semantic_layer.yaml")


@pytest.fixture(scope="module")
def examples():
    return load_examples("config/few_shot_examples.yaml")


@pytest.fixture(scope="module")
def embedder():
    return default_embedder()


@pytest.fixture(scope="module")
def flt(schema, layer, embedder):
    return SchemaFilter(schema, layer, embedder, config=ALWAYS)


@pytest.fixture(scope="module")
def big(schema, layer, examples, embedder):
    big_schema = with_distractors(schema)
    builder = PromptBuilder(big_schema, layer, examples)
    return big_schema, builder, SchemaFilter(big_schema, layer, embedder, builder=builder)


def recall_report(f: SchemaFilter):
    hit = total = complete = n_tables = 0
    misses = []
    for item in RECALL["questions"]:
        sel = f.select(item["q"])
        need = set(item["tables"])
        got = need & set(sel.tables)
        hit, total = hit + len(got), total + len(need)
        complete += got == need
        n_tables += len(sel.tables)
        if got != need:
            misses.append((item["q"], sorted(need - got)))
    n = len(RECALL["questions"])
    return hit / total, complete, n, n_tables / n, misses


# ------------------------------------------------------------------ recall
def test_recall_on_tuning_set(flt):
    recall, complete, n, avg, misses = recall_report(flt)
    print(f"\n13 tables: recall={recall:.3f} complete={complete}/{n} avg_tables={avg:.1f} misses={misses}")
    assert recall >= 0.95, misses
    assert avg <= 6.5  # precision guard: selecting everything would be "perfect" recall


def test_recall_with_150_distractor_tables(big, layer, embedder):
    big_schema, _, _ = big
    f = SchemaFilter(big_schema, layer, embedder, config=ALWAYS)
    recall, complete, n, avg, misses = recall_report(f)
    print(f"\n{len(big_schema.tables)} tables: recall={recall:.3f} complete={complete}/{n} "
          f"avg_tables={avg:.1f} misses={misses}")
    assert recall >= 0.95, misses
    assert avg <= 10


def test_scale_filtered_prompt_fits_where_unfiltered_cannot(big):
    big_schema, builder, f = big  # mode="auto" with a builder
    assert len(big_schema.tables) > 150
    q = "Which carrier has the shortest average time from order placement to delivery?"
    with pytest.raises(PromptTooLarge):
        builder.build(q)  # the whole warehouse does not fit
    sel = f.select(q)
    assert sel.filtered and not sel.fell_back
    assert {"shipments", "orders"} <= set(sel.tables)
    prompt = builder.build(q, tables=sel.tables)
    assert prompt.meta.estimated_tokens <= builder.config.token_budget


# ------------------------------------------------------------------ selection routes
def test_lexical_hits(flt):
    sel = flt.select("How many PayPal payments had a refund?")
    assert any("value 'paypal'" in r for r in sel.reasons["payments"])
    assert any("table name 'refund'" in r for r in sel.reasons["refunds"])
    # No stemming: "refunded" is not a lexical hit for refunds. The SEMANTIC route must
    # cover it. This is why the selection is a hybrid.
    verb = flt.select("How many PayPal payments were refunded?")
    assert not any(r.startswith("lexical") for r in verb.reasons["refunds"])
    assert any(r.startswith("semantic") for r in verb.reasons["refunds"])


def test_glossary_hits_include_ambiguous_terms(flt):
    sel = flt.select("How many VIP customers are there?")
    assert any(r.startswith("glossary: 'VIP customer'") for r in sel.reasons["customers"])
    # 'revenue' is ambiguous: ALL interpretations' tables must be available to Step 4.
    rev = flt.select("What was revenue last quarter?")
    assert any(r.startswith("glossary: 'revenue'") for r in rev.reasons["orders"])
    assert any(r.startswith("glossary: 'revenue'") for r in rev.reasons["refunds"])


def test_join_graph_bridges(schema, layer):
    g = JoinGraph(schema, layer)
    assert g.bridge_tables({"reviews", "categories"}) == {"products"}
    assert g.bridge_tables({"shipments", "customers"}) == {"orders"}  # via the curated hint
    assert g.bridge_tables({"orders"}) == set()
    # Without the hint, shipments is an island: no path, nothing (wrongly) invented.
    assert JoinGraph(schema, layer, use_hints=False).bridge_tables({"shipments", "customers"}) == set()


def test_shortest_path_is_not_always_the_intended_path(schema, layer):
    """Documented limitation: customers -> categories is shortest via REVIEWS
    (customers-reviews-products-categories, 3 hops), not via orders/order_items (4 hops).
    For 'units bought per category' that bridge is wrong; semantic/lexical hits must
    supply order_items. Bridging guarantees connectivity, not the right path."""
    assert JoinGraph(schema, layer).bridge_tables({"customers", "categories"}) == {"products", "reviews"}


def test_filter_uses_bridge_when_link_table_is_not_mentioned(schema, layer, embedder):
    f = SchemaFilter(schema, layer, embedder,
                     config=FilterConfig(mode="always", top_k=1, relative_margin=0))
    sel = f.select("How many shipments went to Toronto addresses?")
    assert {"shipments", "addresses"} <= set(sel.tables)
    # shipments -> orders -> customers -> addresses: both link tables come from bridging.
    assert any(r.startswith("bridge") for r in sel.reasons["orders"])
    assert any(r.startswith("bridge") for r in sel.reasons["customers"])


# ------------------------------------------------------------------ modes and fallback
def test_auto_mode_sends_everything_when_it_fits(schema, layer, examples, embedder):
    f = SchemaFilter(schema, layer, embedder, builder=PromptBuilder(schema, layer, examples))
    sel = f.select("How many orders were cancelled in 2024?")
    assert sel.tables == sorted(t.name for t in schema.tables)
    assert not sel.filtered and sel.reasons["orders"] == ["full-schema: fits the budget"]
    # The confidence signal is still computed even though nothing was filtered.
    assert sel.best_score is not None and not sel.low_confidence
    off = f.select("What is the capital of Australia?")
    assert not off.filtered and off.low_confidence and not off.fell_back


def test_never_mode_and_auto_requires_builder(schema, layer, embedder):
    f = SchemaFilter(schema, layer, embedder, config=FilterConfig(mode="never"))
    assert len(f.select("anything").tables) == len(schema.tables)
    with pytest.raises(ValueError, match="needs a PromptBuilder"):
        SchemaFilter(schema, layer, embedder)  # default mode is auto


def test_off_topic_questions_fall_back(flt):
    for q in RECALL["off_topic"]:
        sel = flt.select(q)
        assert sel.fell_back and sel.low_confidence, (q, sel.best_score)
        assert len(sel.tables) == 13
    for item in RECALL["questions"]:  # and no on-topic question is mistaken for off-topic
        assert not flt.select(item["q"]).low_confidence, item["q"]


# ------------------------------------------------------------------ documents and cache
def test_documents_never_contain_sensitive_values(schema, layer, engine):
    from sqlalchemy import text

    blob = "\n".join(d.text for d in build_documents(schema, layer))
    assert "@example.com" not in blob and "555-" not in blob
    with engine.connect() as conn:
        names = conn.execute(text("SELECT name FROM customers LIMIT 20")).scalars().all()
        reviews = conn.execute(text(
            "SELECT DISTINCT review_text FROM reviews WHERE review_text IS NOT NULL")).scalars().all()
    for value in [*names, *reviews]:
        assert value not in blob, value
    email_doc = next(d for d in build_documents(schema, layer) if d.key == "customers.email")
    assert "Values:" not in email_doc.text


def test_cache_reembeds_only_changed_documents(schema, layer, tmp_path):
    inner = FastEmbedEmbedder()
    first = CachedEmbedder(inner, cache_dir=tmp_path)
    SchemaFilter(schema, layer, first, config=ALWAYS)
    n_docs = len(build_documents(schema, layer))
    assert first.computed == n_docs

    second = CachedEmbedder(inner, cache_dir=tmp_path)  # fresh process, same cache file
    SchemaFilter(schema, layer, second, config=ALWAYS)
    assert second.computed == 0

    edited = layer.model_copy(update={"column_descriptions": {
        **layer.column_descriptions, "refunds.amount": "Money given back to the customer, USD."}})
    third = CachedEmbedder(inner, cache_dir=tmp_path)
    SchemaFilter(schema, edited, third, config=ALWAYS)
    assert third.computed == 1  # only the refunds.amount document changed


def test_selection_is_deterministic(flt):
    q = "Which suppliers provide the most expensive products on average?"
    assert flt.select(q) == flt.select(q)


def test_selection_plugs_into_prompt_builder(flt, schema, layer, examples):
    q = "How many payments were made with PayPal in 2025?"
    sel = flt.select(q)
    prompt = PromptBuilder(schema, layer, examples).build(q, tables=sel.tables)
    assert prompt.meta.tables == sel.tables
    assert "CREATE TABLE payments" in prompt.context
    assert len(make_distractor_tables()) >= 150


def test_documents_withhold_sensitive_values_even_if_upstream_leaks(schema, layer):
    """Defense in depth (same blind spot as Step 2): Step 1 never stores samples for
    sensitive columns, so simulate an upstream bug and check documents still refuse."""
    customers = schema.table("customers")
    leaky_email = customers.column("email").model_copy(
        update={"sample_values": ["alice@example.com"], "distinct_count": 1})
    leaky_customers = customers.model_copy(update={"columns": [
        leaky_email if c.name == "email" else c for c in customers.columns]})
    leaky_schema = schema.model_copy(update={"tables": [
        leaky_customers if t.name == "customers" else t for t in schema.tables]})
    blob = "\n".join(d.text for d in build_documents(leaky_schema, layer))
    assert "alice@example.com" not in blob


def test_the_default_embedder_is_one_shared_instance():
    """Each instance loads its own copy of the model: three copies ran a 512 MB host out of memory."""
    from text2sql.retrieval import default_embedder

    assert default_embedder() is default_embedder()
