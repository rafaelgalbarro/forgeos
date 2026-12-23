from app.main import IBKRClient


def test_ledger_rows_give_cash_per_currency_and_nothing_else(monkeypatch):
    c = IBKRClient()
    monkeypatch.setattr(c, "_known_accounts", lambda: ["U1"])
    c.accountSummary(9101, "U1", "NetLiquidation", "349", "EUR")
    c.accountSummary(9102, "U1", "$LEDGER-CashBalance", "213.4", "USD")
    c.accountSummary(9102, "U1", "$LEDGER-CashBalance", "34.9", "EUR")
    c.accountSummary(9102, "U1", "$LEDGER-CashBalance", "234.9", "BASE")
    c.accountSummary(9102, "U1", "$LEDGER-TotalCashBalance", "999", "USD")
    c.accountSummary(9102, "All", "$LEDGER-CashBalance", "500", "USD")
    assert set(c.account_data) == {"U1"}
    assert set(c.account_data["U1"]) == {"NetLiquidation", "CashBalance_USD", "CashBalance_EUR"}
    assert c.account_data["U1"]["CashBalance_USD"]["value"] == "213.4"
