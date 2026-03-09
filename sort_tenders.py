import csv
import json
import re
from pathlib import Path

from config import settings

TEXT_DIR = settings.extracted_text_dir
OUT_CSV = settings.data_dir / "tender_classification.csv"
OUT_JSON = settings.data_dir / "tender_classification.json"

CATEGORY_RULES = {
    "office_supplies": [
        "office supplies", "stationery", "paper", "binders", "pens",
        "toner", "ink cartridge", "printer paper", "desk supplies"
    ],
    "it_hardware": [
        "laptop", "desktop", "monitor", "printer", "server", "network switch",
        "keyboard", "mouse", "computer equipment", "it equipment", "tablet"
    ],
    "software_saas": [
        "software", "subscription", "licence", "license", "saas", "cloud",
        "content management system", "cms", "platform"
    ],
    "furniture": [
        "furniture", "desk", "chair", "cabinet", "workstation", "table",
        "shelving", "office furnishing"
    ],
    "medical_supplies": [
        "medical supplies", "gloves", "mask", "syringe", "bandage",
        "clinical", "hospital supplies", "diagnostic"
    ],
    "filters_maintenance": [
        "filter", "hvac", "maintenance supplies", "fan drive", "belt",
        "relay", "parts", "replacement parts"
    ],
    "construction": [
        "construction", "contractor", "excavation", "concrete", "renovation",
        "building envelope", "roofing", "electrical contractor"
    ],
    "consulting": [
        "consulting", "consultant", "advisory", "strategy", "professional services",
        "facilitation", "assessment", "evaluation services"
    ],
    "aviation_logistics": [
        "air charter", "charter services", "air carrier", "aviation",
        "fuel caching", "aircraft", "transport canada"
    ],
}

POSITIVE_WEIGHTS = {
    "office_supplies": 30,
    "it_hardware": 25,
    "software_saas": 10,
    "furniture": 25,
    "medical_supplies": 18,
    "filters_maintenance": 18,
}

NEGATIVE_WEIGHTS = {
    "construction": 70,
    "consulting": 45,
    "aviation_logistics": 80,
}

DISQUALIFIER_PATTERNS = [
    (r"air operator certificate|AOC", "requires licensed air carrier"),
    (r"transport canada", "transport-sector licensing/regulatory requirement"),
    (r"must be.*engineer|professional engineer", "requires engineering credentials"),
    (r"bid bond|performance bond|consent of surety", "bonding requirement"),
    (r"security clearance", "security clearance requirement"),
    (r"mandatory site visit", "mandatory site visit"),
    (r"must have previous experience", "prior experience requirement"),
    (r"must be manufacturer authorized", "manufacturer authorization requirement"),
]

CLOSING_PATTERNS = [
    r"closing(?: date| time)?[:\s]+([^\n]+)",
    r"tender closes?[:\s]+([^\n]+)",
    r"submission deadline[:\s]+([^\n]+)",
    r"no later than ([^\n]+)",
]


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def detect_categories(text: str):
    matches = {}
    for category, keywords in CATEGORY_RULES.items():
        hit_words = [kw for kw in keywords if kw.lower() in text]
        if hit_words:
            matches[category] = hit_words
    return matches


def detect_disqualifiers(raw_text: str):
    found = []
    for pattern, label in DISQUALIFIER_PATTERNS:
        if re.search(pattern, raw_text, flags=re.IGNORECASE):
            found.append(label)
    return found


def extract_closing(raw_text: str):
    for pat in CLOSING_PATTERNS:
        m = re.search(pat, raw_text, flags=re.IGNORECASE)
        if m:
            return m.group(1).strip()
    return ""


def score_tender(category_hits, disqualifiers):
    score = 0

    for category in category_hits:
        score += POSITIVE_WEIGHTS.get(category, 0)
        score -= NEGATIVE_WEIGHTS.get(category, 0)

    score -= len(disqualifiers) * 20

    score = max(0, min(score, 100))
    return score


def choose_primary_category(category_hits):
    if not category_hits:
        return "unknown"

    best = sorted(category_hits.items(), key=lambda kv: len(kv[1]), reverse=True)[0]
    return best[0]


def decision_from_score(score):
    if score >= 70:
        return "pursue"
    if score >= 40:
        return "review"
    return "ignore"


def summarize_reason(primary_category, category_hits, disqualifiers):
    reasons = []
    if primary_category != "unknown":
        reasons.append(f"Primary category appears to be {primary_category.replace('_', ' ')}")
    if category_hits:
        flat = []
        for words in category_hits.values():
            flat.extend(words[:3])
        if flat:
            reasons.append("Matched keywords: " + ", ".join(flat[:6]))
    if disqualifiers:
        reasons.append("Disqualifiers: " + ", ".join(disqualifiers[:4]))
    return " | ".join(reasons)


def process_file(path: Path):
    raw_text = path.read_text(encoding="utf-8", errors="ignore")
    text = normalize_text(raw_text)

    category_hits = detect_categories(text)
    disqualifiers = detect_disqualifiers(raw_text)
    score = score_tender(category_hits, disqualifiers)
    decision = decision_from_score(score)
    primary_category = choose_primary_category(category_hits)
    closing = extract_closing(raw_text)

    return {
        "file": path.name,
        "reference": path.stem,
        "primary_category": primary_category,
        "score": score,
        "decision": decision,
        "closing": closing,
        "matched_keywords": json.dumps(category_hits, ensure_ascii=False),
        "disqualifiers": json.dumps(disqualifiers, ensure_ascii=False),
        "reason_summary": summarize_reason(primary_category, category_hits, disqualifiers),
    }


def main():
    files = sorted(TEXT_DIR.glob("*.txt"))
    results = [process_file(f) for f in files]

    with open(OUT_CSV, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "file", "reference", "primary_category", "score",
                "decision", "closing", "matched_keywords",
                "disqualifiers", "reason_summary"
            ]
        )
        writer.writeheader()
        writer.writerows(results)

    OUT_JSON.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"Wrote {OUT_CSV}")
    print(f"Wrote {OUT_JSON}")

    print("\nTop opportunities:")
    ranked = sorted(results, key=lambda r: r["score"], reverse=True)
    for row in ranked[:10]:
        print(f"{row['score']:>3} | {row['decision']:<7} | {row['reference']} | {row['primary_category']}")

if __name__ == "__main__":
    main()
