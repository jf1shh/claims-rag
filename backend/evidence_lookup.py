"""Narrow lookups over served evidence. Return None for general synthesis on unfamiliar layouts."""
import re
from decimal import Decimal

from backend import claims_tools as ct

RENTAL_RIDER = "Endorsement_Rental_Car_Upgrade.docx"


def _source(matches, name):
    texts = {m["content"] for m in matches if m["filename"] == name and not m.get("claim_id")}
    return texts.pop() if len(texts) == 1 else ""


# Documents indexed before 2026-12-30 hold pandas' fixed-width Excel output, later ones hold cells
# separated by " | ". Both read the same once the separators are dropped.
# Require the full schema and every row, so a missing cell cannot shift a value.
_COLUMNS = ("Policy Plan", "Coverage Category", "Coverage Limit ($)", "Standard Deductible ($)",
            "Towing & Roadside Assistance", "Rental Reimbursement ($/Day)")
_ROW = re.compile(r"(\w+ Auto \(Plan [A-Z]\)) (Comprehensive Perils|Collision Damage|Collision Only) "
                  r"(Actual Cash Value \(ACV\)) (\d{1,8}) "
                  r"(Capped at \$\d+/event|Full Coverage \(Unlimited\)|Not Covered) (\d+)")


def _policy_rows(text):
    lines = [" ".join(line.replace(" | ", " ").split()) for line in text.splitlines() if line.strip()]
    if len(lines) < 3 or not lines[0].startswith("--- Sheet:") or lines[1] != " ".join(_COLUMNS):
        return []
    rows = []
    for line in lines[2:]:
        match = _ROW.fullmatch(line)
        if not match:
            return []
        rows.append(dict(zip(_COLUMNS, match.groups(), strict=True)))
    return rows


def label_policy_table(match):
    """Render labels next to values inside the untrusted source block, before budgeting."""
    text = match["content"]
    if match["filename"] != ct.DEDUCTIBLE_TABLE:
        return text
    rows = _policy_rows(text)
    if not rows:
        return text
    return "\n".join([text.strip().splitlines()[0]] + [
        " | ".join(f"{key}: {value}" for key, value in row.items()) for row in rows
    ])


def _deductible(q, matches):
    lookup = re.fullmatch(
        r"(?:what is |what's |show )?(?:the )?(?:standard )?(?:plan ([a-z]) )?"
        r"(collision|comprehensive)(?: perils)? deductible(?: (?:under|for|on) plan ([a-z]))?", q)
    if not lookup:
        return None
    before, coverage, after = lookup.groups()
    if bool(before) == bool(after):
        return None
    plan = (before or after).upper()
    rows = [row for row in _policy_rows(_source(matches, ct.DEDUCTIBLE_TABLE))
            if row["Policy Plan"].endswith(f"(Plan {plan})")
            and row["Coverage Category"].lower().startswith(coverage)]
    if len(rows) != 1:
        return None
    amount = Decimal(rows[0]["Standard Deductible ($)"])
    return (f"Plan {plan} has a {ct.fmt(amount)} {coverage} deductible. "
            f"The coverage limit is {rows[0]['Coverage Limit ($)']}. Source: {ct.DEDUCTIBLE_TABLE}.")


def _labor(q, matches):
    q = re.sub(r"^(?:what is |what's |show )?(?:the )?", "", q)
    text = " ".join(_source(matches, ct.LABOR_SOP).split())
    years = re.findall(r"(?:capped hourly labor rates|hourly labor guidelines) for the (\d{4}) calendar year:", text)
    if len(years) != 1:
        return None
    year = years[0]
    q = re.sub(rf" (?:under|in|for) (?:the )?{year}(?: standard labor rate guidelines)?$", "", q)
    group = re.fullmatch(
        r"(?:what are (?:the )?)?(?:(?:capped )?labor rates|labor (?:rate )?guidelines) for (.+)", q)
    if group:
        labels = {label.lower().replace(" / ", "/"): (label, ct.LABOR_CAPS[key])
                  for key, label in ct.LABOR_CAP_LABELS.items()}
        requested = re.split(r", (?:and )?| and ", group[1].replace(" / ", "/"))
        if len(set(requested)) != len(requested) or not all(name in labels for name in requested):
            return None
        lines = [f"Sample labor guidelines for {year}:"]
        for name in requested:
            label, expected = labels[name]
            rates = re.findall(re.escape(label) + r": \$(\d{1,5}) per hour\b", text)
            if rates != [str(expected)]:
                return None
            lines.append(f"- {label}: ${rates[0]} per hour")
        if "refinishing/painting" in requested:
            materials = re.findall(r"paint materials (?:are capped at|guideline is) \$(\d+) per refinish hour",
                                   text, re.I)
            if len(materials) == 1:
                lines.append(f"- Paint materials (separate from labor): ${materials[0]} per refinish hour")
        return "\n".join(lines) + f"\n\nSource: {ct.LABOR_SOP}. The adjuster reviews whether these guidelines apply."
    rate_term = r"(?:(?:labor rate|hourly|rate|labor) (?:cap|guideline)|labor rate)"
    for key, label in ct.LABOR_CAP_LABELS.items():
        term = re.escape(label.lower())
        if re.fullmatch(rf"(?:{rate_term} for {term}|{term} {rate_term})", q):
            rates = re.findall(re.escape(label) + r": \$(\d{1,5}) per hour\b", text)
            if rates == [str(ct.LABOR_CAPS[key])]:
                return f"The {year} {label} guideline is ${rates[0]} per hour. Source: {ct.LABOR_SOP}."
    return None


def _rental(q, matches):
    rider = r"(?:the )?(?:premium )?rental (?:vehicle )?upgrade rider"
    daily = r"daily (?:rental )?(?:reimbursement|limit|cap)"
    question = re.sub(r"^(?:what is |what's |show )?(?:the )?", "", q)
    if not re.fullmatch(rf"(?:how much does {rider} increase (?:the )?{daily}|"
                        rf"{rider} {daily}|{daily} (?:for|under) {rider})", question):
        return None
    text = " ".join(_source(matches, RENTAL_RIDER).split())
    rates = re.findall(r"The daily reimbursement limit is increased from (\$\d{1,5}) per day to "
                       r"(\$\d{1,5}) per day\b", text)
    if len(rates) == 1 and "Rental reimbursement is strictly limited to the actual time of active repairs." in text:
        old, new = rates[0]
        return (f"The rider raises the daily rental reimbursement limit from {old} to {new} per day, "
                f"only for the actual time of active repairs. Source: {RENTAL_RIDER}.")
    return None


def _equipment(q, claim, matches):
    if not claim or not re.search(r"\b(custom equipment|cpe)\b", q) or not re.search(r"\bexceed[s]?\b", q):
        return None
    if not re.search(r"\b(?:cap|limit)\b", q) or re.search(
            r"\b(?:if|unless|assuming|excluding|without|deductible|hypothetical|payout)\b|\$", q):
        return None
    form = " ".join(_source(matches, ct.CPE_FORM).split())
    standard = ct.CPE_STANDARD_LIMIT
    if form.count("the standard limit for custom equipment") != 1:
        return None
    if f"the standard limit for custom equipment is capped at ${standard:,}," not in form:
        return None
    endorsements = [e for e in claim["endorsements"] if e.startswith("Custom Equipment")]
    if len(endorsements) != 1 or not re.fullmatch(r"Custom Equipment \(\$(?:\d{1,8}|\d{1,3}(?:,\d{3}){1,2})(?:\.\d{1,2})?k? limit\)",
                                                 endorsements[0], re.I):
        return None
    declared = ct.endorsement_limit(endorsements[0])
    receipts = [m for m in matches if m.get("claim_id") == claim["id"] and "Total Invoice:" in m["content"]]
    if len(receipts) != 1:
        return None
    receipt = receipts[0]
    if not re.fullmatch(r"[\w .-]{1,160}", receipt["filename"]):
        return None
    text = receipt["content"]
    if not text.startswith("Receipt:") or f"Customer: {claim['insured']}" not in text.splitlines():
        return None
    # Only itemized, installed custom equipment. Never treat the repair estimate as a receipt.
    amount = r"\$(\d{1,3}(?:,\d{3}){0,2}(?:\.\d{2})?)"
    invoice = re.search(r"(?m)^Purchased Items:\n((?:- .+\n)+)Total Invoice: " + amount + r"$", text)
    if not invoice or text.count("Total Invoice:") != 1 or "custom equipment" not in text.lower():
        return None
    items = []
    for line in invoice[1].splitlines():
        item = re.fullmatch(r"- [^:]+: " + amount + r" \(Installed\)", line)
        if not item:
            return None
        items.append(ct.money(item[1]))
    total = ct.money(invoice[2])
    if sum(items) != total or declared == standard:
        return None

    def compare(limit):
        if total == limit:
            return "equals"
        direction = "above" if total > limit else "below"
        return f"is {ct.fmt(abs(total - limit))} {direction}"

    return (f"The receipt ({receipt['filename']}) totals {' + '.join(map(ct.fmt, items))} = {ct.fmt(total)}. "
            f"It {compare(declared)} the claim dossier's declared limit of {ct.fmt(declared)} "
            f"and {compare(standard)} the standard Form 402 limit of {ct.fmt(standard)} "
            f"({ct.CPE_FORM}). The limits differ. Confirm the applicable endorsement before using either amount.")


def lookup_answer(query, matches, claim_id, claims):
    q = " ".join(query.lower().split()).rstrip("?.")
    if claim_id:
        if "custom equipment" in q or "cpe" in q:
            return _equipment(q, claims.get(claim_id), matches)
        return None
    return _deductible(q, matches) or _labor(q, matches) or _rental(q, matches)
