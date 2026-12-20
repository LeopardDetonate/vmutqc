# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Small explicit objective metric contract; no financial inference or unit substitution."""

# Exact US GAAP standard tags. Do not silently substitute alternate revenue tags,
# custom extensions, IFRS concepts, or year-to-date flows for quarterly flows.
# Revenues is a distinct reported concept, not an alias for ASC 606 revenue.
# (factor, metric, duration rather than instant)
SEC_METRICS: dict[str, tuple[str, str, bool]] = {
    "RevenueFromContractWithCustomerExcludingAssessedTax": (
        "demand_growth",
        "revenue_contract_ex_tax",
        True,
    ),
    "Revenues": ("demand_growth", "reported_revenues", True),
    "OperatingIncomeLoss": ("operational_efficiency", "operating_income", True),
    "NetIncomeLoss": ("financial_strength", "net_income", True),
    "NetCashProvidedByUsedInOperatingActivities": (
        "financial_strength",
        "operating_cash_flow",
        True,
    ),
    "Assets": ("financial_strength", "total_assets", False),
    "Liabilities": ("financial_strength", "total_liabilities", False),
    "StockholdersEquity": ("financial_strength", "stockholders_equity", False),
    "CashAndCashEquivalentsAtCarryingValue": (
        "financial_strength",
        "cash_and_equivalents",
        False,
    ),
}
FINANCIAL_DELAY_DAYS = 120
POLICY_METRIC = "overnight_target_rate"
