"""Plans and their invoice allowance.

quota  = invoices that may be uploaded per period (None = unlimited)
period = "month" (counter resets on the 1st, UTC) or None (one allowance for the account's life)
Prices are display only; billing is not handled here.
"""
PLANS = {
    "free":       {"label": "Essai gratuit", "quota": 10,   "period": None,    "price": "Gratuit"},
    "essentiel":  {"label": "Essentiel",     "quota": 300,  "period": "month", "price": "490 MAD HT / mois"},
    "pro":        {"label": "Pro",           "quota": 1500, "period": "month", "price": "1 490 MAD HT / mois"},
    "entreprise": {"label": "Entreprise",    "quota": None, "period": "month", "price": "Sur devis"},
    "onprem":     {"label": "On-Premise",    "quota": None, "period": None,    "price": "Licence"},
}


def get(plan: str) -> dict:
    return PLANS.get(plan) or PLANS["free"]


def public() -> list[dict]:
    return [{"id": k, **v} for k, v in PLANS.items()]
