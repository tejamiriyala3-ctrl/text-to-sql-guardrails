"""~150 synthetic distractor tables, built IN MEMORY only (never in the database).

They simulate a large warehouse so the schema filter is tested where it matters. A few are
deliberate near-duplicates of real tables (orders_archive, stg_orders, ...), the classic
case embeddings can't disambiguate.
"""
from __future__ import annotations

import random

from text2sql.schema.models import ColumnInfo, SchemaInfo, TableInfo, compute_fingerprint

DOMAINS = {
    "hr": ["employees", "departments", "payroll_runs", "timesheets", "leave_requests", "job_postings",
           "candidates", "interviews", "performance_reviews", "benefits_enrollments", "training_courses",
           "headcount_plans"],
    "marketing": ["campaigns", "email_sends", "ad_spend_daily", "landing_pages", "utm_sources",
                  "newsletter_subscribers", "promotions_calendar", "influencer_contracts", "seo_keywords",
                  "brand_mentions", "audience_segments", "creative_assets"],
    "finance": ["gl_entries", "ap_invoices", "budgets", "cost_centers", "fx_rates", "bank_statements",
                "tax_filings", "expense_reports", "vendor_contracts", "cash_forecasts", "journal_batches",
                "fixed_assets"],
    "logistics": ["warehouses", "trucks", "delivery_routes", "dock_appointments", "freight_quotes",
                  "pallet_scans", "fuel_logs", "driver_shifts", "yard_moves", "customs_declarations",
                  "packaging_materials", "cold_chain_readings"],
    "support": ["tickets", "ticket_comments", "sla_policies", "agent_schedules", "csat_surveys",
                "knowledge_articles", "call_recordings", "chat_transcripts", "escalations", "macros",
                "support_queues", "agent_skills"],
    "web": ["page_views", "sessions", "click_events", "ab_tests", "ab_assignments", "search_queries",
            "cart_events", "error_logs", "feature_flags", "device_fingerprints", "referrers",
            "page_speed_samples"],
    "it": ["servers", "deployments", "incidents", "oncall_rotations", "access_requests", "licenses",
           "backups", "vulnerabilities", "change_requests", "monitoring_alerts", "dns_records",
           "certificates"],
    "facilities": ["buildings", "rooms", "room_bookings", "maintenance_orders", "energy_readings",
                   "parking_permits", "visitor_logs", "badge_swipes", "cleaning_schedules",
                   "furniture_inventory", "lease_agreements", "safety_inspections"],
    "legal": ["contracts", "contract_clauses", "litigation_cases", "trademarks", "patents",
              "compliance_trainings", "policy_documents", "data_requests", "nda_records", "board_minutes",
              "regulatory_filings", "audit_findings"],
    "manufacturing": ["work_orders", "bill_of_materials", "machine_runs", "quality_checks",
                      "defect_reports", "production_lines", "shift_outputs", "tooling", "raw_materials",
                      "scrap_logs", "calibration_records", "maintenance_windows"],
    "research": ["experiments", "lab_samples", "grant_applications", "publications", "datasets_catalog",
                 "model_runs", "survey_responses", "focus_groups", "prototype_builds", "patent_ideas",
                 "research_budgets", "peer_reviews"],
}
DOMAINS["procurement"] = [
    "purchase_requisitions", "purchase_orders_internal", "rfq_responses", "supplier_scorecards",
    "goods_receipts", "spend_categories", "approval_chains", "catalog_punchouts",
]
DOMAINS["sales_ops"] = [
    "leads", "opportunities", "territories", "quotas", "commission_plans", "pipeline_snapshots",
    "account_plans", "partner_referrals",
]
NEAR_DUPLICATES = {
    "orders_archive": "Archived copy of orders placed before 2023. Not maintained.",
    "stg_orders": "Staging table for the nightly orders load. Raw, unvalidated.",
    "orders_v2": "Experimental new orders model. Not used in reporting.",
    "customer_snapshots": "Monthly snapshot of customer attributes for the data science team.",
    "payments_staging": "Raw payment events from the processor before reconciliation.",
    "shipment_events": "Carrier tracking events (scans) per parcel.",
}
COLUMN_POOL = [
    ("created_at", "timestamp", "temporal", "When the record was created"),
    ("updated_at", "timestamp", "temporal", "When the record was last changed"),
    ("owner_id", "integer", "numeric", "Internal owner of the record"),
    ("description", "text", "text", "Free-text description"),
    ("amount_usd", "numeric(12, 2)", "numeric", "Monetary amount in USD"),
    ("status_code", "text", "text", "Workflow status"),
    ("region", "text", "text", "Geographic region"),
    ("score", "numeric(5, 2)", "numeric", "Computed score"),
    ("is_active", "boolean", "boolean", "Whether the record is active"),
    ("external_ref", "text", "text", "Identifier in an external system"),
    ("priority", "integer", "numeric", "Priority from 1 (high) to 5 (low)"),
    ("notes", "text", "text", "Notes"),
]


def _table(name: str, comment: str, rng: random.Random) -> TableInfo:
    cols = [ColumnInfo(name="id", type="INTEGER", kind="numeric", nullable=False, is_primary_key=True)]
    for col, typ, kind, desc in sorted(rng.sample(COLUMN_POOL, rng.randint(5, 8))):
        cols.append(ColumnInfo(name=col, type=typ.upper(), kind=kind, nullable=True, comment=desc))
    return TableInfo(name=name, comment=comment, row_estimate=rng.randint(100, 5_000_000),
                     primary_key=["id"], columns=cols)


def make_distractor_tables(seed: int = 7) -> list[TableInfo]:
    rng = random.Random(seed)
    tables = []
    for domain, entities in DOMAINS.items():
        for entity in entities:
            readable = entity.replace("_", " ")
            tables.append(_table(f"{domain}_{entity}", f"{domain.upper()} system: {readable}.", rng))
    for name, comment in NEAR_DUPLICATES.items():
        tables.append(_table(name, comment, rng))
    return tables


def with_distractors(schema: SchemaInfo) -> SchemaInfo:
    tables = sorted([*schema.tables, *make_distractor_tables()], key=lambda t: t.name)
    return schema.model_copy(update={"tables": tables, "structure_fingerprint": compute_fingerprint(tables)})
