from app.main import IBKRClient


def test_ledger_prefix_gives_cash_per_currency_and_nothing_else():
    c = IBKRClient()
    c.accountSummary(9101, "U1", "UnrealizedPnL", "5", "EUR")
    c.updateAccountValue("$LEDGER-CashBalance", "213.4", "USD", "U1")
    c.updateAccountValue("$LEDGER-CashBalance", "34.9", "EUR", "U1")
    c.updateAccountValue("$LEDGER-CashBalance", "234.9", "BASE", "U1")
    c.updateAccountValue("$LEDGER-UnrealizedPnL", "999", "USD", "U1")
    tags = c.account_data["U1"]
    assert tags["CashBalance_USD"]["value"] == "213.4"
    assert tags["CashBalance_EUR"]["value"] == "34.9"
    assert "CashBalance_BASE" not in tags
    assert tags["UnrealizedPnL"]["value"] == "5"
