"""Indian personal-name generation for the image-harvest seed loop.

TEXT-ONLY: never sends image pixels/bytes to any model. Offline combinatorial
fallback keeps the loop running when the LLM is disabled or fails.
"""

from __future__ import annotations

import json
import os
import random
import re
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlparse

from . import names

# ── curated lists (offline generator) ────────────────────────────────

_MALE_FIRST: tuple[str, ...] = (
    "Aarav", "Abhay", "Abhinav", "Aditya", "Ajay", "Akash", "Amit", "Amol",
    "Anand", "Anil", "Anirudh", "Ankit", "Anuj", "Arjun", "Arun", "Ashok",
    "Avinash", "Balaji", "Bhaskar", "Bharat", "Chandan", "Chandra", "Deepak",
    "Dev", "Dhruv", "Dilip", "Dinesh", "Farhan", "Ganesh", "Gaurav", "Girish",
    "Gopal", "Govind", "Harish", "Harsh", "Hemant", "Imran", "Inder", "Ishan",
    "Jagdish", "Jai", "Jatin", "Jayesh", "Kabir", "Kailash", "Kamal", "Karan",
    "Karthik", "Kiran", "Kishore", "Krishna", "Kumar", "Kunal", "Lakshman",
    "Lokesh", "Madhav", "Mahesh", "Manish", "Manoj", "Mohan", "Mukesh",
    "Naveen", "Neeraj", "Nikhil", "Nilesh", "Nitin", "Omkar", "Pankaj",
    "Parth", "Pradeep", "Prakash", "Pranav", "Prashant", "Pravin", "Prem",
    "Rahul", "Raj", "Rajan", "Rajesh", "Rakesh", "Ramesh", "Ranjit", "Ravi",
    "Rohan", "Rohit", "Sachin", "Sagar", "Sajid", "Sameer", "Sandeep",
    "Sanjay", "Santosh", "Satish", "Saurabh", "Shankar", "Sharad", "Shashank",
    "Shivam", "Shyam", "Siddharth", "Soham", "Suresh", "Surya", "Tarun",
    "Tejas", "Uday", "Umesh", "Varun", "Venkat", "Vikram", "Vinay", "Vineet",
    "Vinod", "Vipul", "Vishal", "Vivek", "Yash", "Yogesh", "Zubin", "Aakash",
    "Abhishek", "Adnan", "Akhil", "Alok", "Amar", "Ameet", "Anmol", "Arnav",
    "Ashwin", "Atul", "Ayaan", "Chetan", "Darshan", "Eshan", "Gautam",
    "Harsha", "Hrithik", "Irfan", "Jaswant", "Kapil", "Lalit", "Mayank",
    "Nadeem", "Naresh", "Pavan", "Raghav", "Rajat", "Rishabh", "Rituraj",
    "Samir", "Shreyas", "Sumeet", "Tanmay", "Uttam", "Vijay", "Waseem",
)

_FEMALE_FIRST: tuple[str, ...] = (
    "Aanya", "Aarti", "Aditi", "Aishwarya", "Akanksha", "Alka", "Amrita",
    "Ananya", "Anjali", "Ankita", "Anusha", "Aparna", "Archana", "Aruna",
    "Ashwini", "Bhavana", "Bhavya", "Chitra", "Deepa", "Deepika", "Devika",
    "Diya", "Divya", "Farida", "Gauri", "Gayatri", "Geeta", "Harini",
    "Heena", "Indira", "Ishita", "Jaya", "Jyoti", "Kajal", "Kalpana",
    "Kamala", "Kavita", "Kiran", "Komal", "Lakshmi", "Lata", "Lavanya",
    "Madhavi", "Madhu", "Malini", "Manisha", "Meena", "Meera", "Megha",
    "Mira", "Monika", "Naina", "Namrata", "Nandini", "Neha", "Nidhi",
    "Nikita", "Nisha", "Padma", "Pallavi", "Pooja", "Poonam", "Pratibha",
    "Preeti", "Priya", "Priyanka", "Radha", "Radhika", "Rajni", "Rani",
    "Rashmi", "Rekha", "Renuka", "Richa", "Ritu", "Rohini", "Sangeeta",
    "Sanjana", "Sarika", "Savita", "Seema", "Shalini", "Shanti", "Shilpa",
    "Shobha", "Shruti", "Shweta", "Sita", "Smita", "Sneha", "Sonal",
    "Sonali", "Sonia", "Sridevi", "Suchitra", "Sudha", "Suman", "Sunita",
    "Supriya", "Sushma", "Swati", "Tanvi", "Tara", "Trisha", "Uma",
    "Usha", "Vaishali", "Vandana", "Varsha", "Vidya", "Vimala", "Yamini",
    "Zara", "Aarohi", "Anika", "Avani", "Charu", "Esha", "Fatima",
    "Hema", "Ira", "Janhvi", "Kiara", "Leela", "Maya", "Naina", "Ojasvi",
    "Parul", "Rhea", "Riya", "Sakshi", "Simran", "Suhani", "Tanya",
    "Urvashi", "Veda", "Yashika", "Anushka", "Bhavna", "Chandni", "Disha",
    "Gitanjali", "Ira", "Jasleen", "Karishma", "Mahima", "Nandita",
)

# Surnames grouped by region — values are (surname, region_label).
_SURNAMES_BY_REGION: dict[str, tuple[str, ...]] = {
    "North / Hindi belt": (
        "Sharma", "Verma", "Gupta", "Agarwal", "Agrawal", "Singh", "Yadav",
        "Mishra", "Tiwari", "Pandey", "Chaturvedi", "Dwivedi", "Trivedi",
        "Srivastava", "Saxena", "Bhatnagar", "Chauhan", "Rathore", "Tomar",
        "Jain", "Bansal", "Goel", "Goyal", "Mittal", "Khanna", "Kapoor",
        "Malhotra", "Chopra", "Arora", "Bedi", "Ahuja", "Sethi", "Bajaj",
        "Tandon", "Mathur", "Saxena", "Negi", "Rawat", "Bisht", "Joshi",
        "Pant", "Nautiyal", "Tripathi", "Dubey", "Shukla", "Upadhyay",
    ),
    "Maharashtra": (
        "Patil", "Deshmukh", "Joshi", "Kulkarni", "Deshpande", "Jadhav",
        "More", "Shinde", "Pawar", "Gaikwad", "Bhosale", "Kale", "Kadam",
        "Chavan", "Sawant", "Naik", "Gokhale", "Apte", "Lele", "Paranjape",
        "Bhave", "Phadke", "Tendulkar", "Mane", "Salvi", "Rane", "Thackeray",
    ),
    "Gujarat": (
        "Patel", "Shah", "Mehta", "Desai", "Joshi", "Trivedi", "Parekh",
        "Modi", "Gandhi", "Amin", "Bhatt", "Dave", "Vora", "Kapadia",
        "Merchant", "Contractor", "Parikh", "Sanghvi", "Sheth", "Thakkar",
        "Chokshi", "Buch", "Gajjar", "Pandya", "Rawal",
    ),
    "Bengal": (
        "Banerjee", "Mukherjee", "Chatterjee", "Banerji", "Mukherji",
        "Chattopadhyay", "Bhattacharya", "Ganguly", "Ghosh", "Bose", "Sen",
        "Das", "Dutta", "Mitra", "Roy", "Sarkar", "Chakraborty", "Pal",
        "Basu", "Ray", "Mazumdar", "Guha", "Saha", "Halder", "Mondal",
    ),
    "Tamil Nadu": (
        "Iyer", "Iyengar", "Subramanian", "Raman", "Krishnan", "Natarajan",
        "Sundaram", "Venkatesan", "Murugan", "Balasubramanian", "Rajan",
        "Pillai", "Nadar", "Gounder", "Thevar", "Chettiar", "Mudaliar",
        "Shanmugam", "Rajendran", "Selvam", "Kannan", "Arumugam", "Palanisamy",
    ),
    "Kerala": (
        "Nair", "Menon", "Pillai", "Nambiar", "Kurup", "Varma", "Panicker",
        "Tharakan", "Warrier", "Namboothiri", "Kaimal", "Unni", "Krishnan",
        "Thomas", "George", "Joseph", "Mathew", "Varghese", "Abraham",
        "Kurian", "Philip", "John", "Jacob", "Cherian",
    ),
    "Karnataka": (
        "Rao", "Hegde", "Shetty", "Gowda", "Reddy", "Naik", "Kamath",
        "Pai", "Bhat", "Shastri", "Iyengar", "Urs", "Kulkarni", "Desai",
        "Patil", "Swamy", "Murthy", "Acharya", "Joishi", "Adiga",
    ),
    "Telugu states": (
        "Reddy", "Rao", "Naidu", "Raju", "Chowdary", "Sharma", "Sastry",
        "Prasad", "Varma", "Goud", "Yadav", "Kumar", "Choudhary", "Naik",
        "Palli", "Setty", "Murthy", "Achari", "Babu", "Rao",
    ),
    "Punjab": (
        "Singh", "Kaur", "Gill", "Dhillon", "Sandhu", "Sidhu", "Brar",
        "Grewal", "Bajwa", "Aulakh", "Chahal", "Mann", "Virk", "Dosanjh",
        "Bedi", "Sodhi", "Khalsa", "Randhawa", "Malhotra", "Arora",
        "Bhatia", "Sethi", "Kapoor", "Ahluwalia",
    ),
    "Odisha": (
        "Patnaik", "Mohanty", "Das", "Sahu", "Nayak", "Behera", "Rout",
        "Mishra", "Panda", "Jena", "Mahapatra", "Samal", "Pradhan",
        "Swain", "Tripathy", "Rath", "Barik", "Mallick",
    ),
    "Assam / Northeast": (
        "Baruah", "Boruah", "Saikia", "Goswami", "Hazarika", "Das",
        "Kalita", "Bora", "Choudhury", "Phukan", "Deka", "Sarma",
        "Thapa", "Rai", "Limbu", "Gurung", "Bhutia", "Lepcha", "Ao",
        "Jamir", "Sangma", "Marak", "Momin",
    ),
    "Kashmir": (
        "Kaul", "Bhat", "Pandit", "Raina", "Dhar", "Tickoo", "Sapru",
        "Kak", "Razdan", "Wani", "Dar", "Mir", "Shah", "Lone", "Bhat",
        "Naqvi", "Qadri", "Sofi", "Reshi",
    ),
    "Goa": (
        "Naik", "Fernandes", "D'Souza", "Pereira", "Rodrigues", "Costa",
        "Silva", "Dias", "Almeida", "Carvalho", "Menezes", "Gomes",
        "Pinto", "Lobo", "Rebello", "Sequeira",
    ),
}

_REGIONS: tuple[str, ...] = tuple(_SURNAMES_BY_REGION.keys())

# Org / media chrome that must never enter the name queue.
_NAME_BLOCKLIST: frozenset[str] = frozenset(
    {
        "the guardian",
        "wikimedia foundation",
        "wikipedia foundation",
        "wikimedia commons",
        "india today",
        "press trust of india",
        "times of india",
        "hindustan times",
        "indian express",
        "ndtv",
        "zee news",
        "reuters",
        "associated press",
        "afp",
        "getty images",
        "shutterstock",
        "creative commons",
        "united nations",
        "world health organization",
        "government of india",
        "ministry of",
        "supreme court",
        "high court",
        "lok sabha",
        "rajya sabha",
        "bbc news",
        "cnn",
        "al jazeera",
        "the hindu",
        "deccan herald",
        "mid day",
        "mumbai mirror",
        "outlook india",
        "scroll.in",
        "the wire",
        "news18",
        "ani news",
        "pti",
        "iansi",
        "unsplash",
        "pexels",
        "flickr",
        "youtube",
        "facebook",
        "instagram",
        "twitter",
        "openverse",
        "internet archive",
        "archive.org",
    }
)

_URL_RE = re.compile(r"(?:https?://|www\.|\.com\b|\.org\b|\.in\b)", re.IGNORECASE)
_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE | re.MULTILINE)


@dataclass
class NameSeed:
    name: str
    gender: str = ""
    region: str = ""
    occupation: str = ""
    source: str = "llm"
    rationale: str = ""
    qid: str = ""


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def namegen_enabled() -> bool:
    raw = (os.environ.get("IMAGE_HARVEST_NAMEGEN_ENABLED") or "true").strip().lower()
    return raw in ("1", "true", "yes", "on")


def namegen_batch_size() -> int:
    return max(1, min(_env_int("IMAGE_HARVEST_NAMEGEN_BATCH", 40), 200))


def _name_key(name: str) -> str:
    return names.normalize_display_name(name).casefold()


def is_plausible_person_name(name: str) -> bool:
    """True when ``name`` looks like a real person, not org/media chrome."""
    cleaned = names.normalize_display_name(name or "")
    if not cleaned:
        return False
    if _URL_RE.search(cleaned):
        return False
    key = cleaned.casefold()
    if key in _NAME_BLOCKLIST:
        return False
    for blocked in _NAME_BLOCKLIST:
        if blocked in key and len(blocked) >= 8:
            return False
    parts = cleaned.split()
    if len(parts) < 2:
        return False
    # Reject all-caps org-ish strings longer than initials.
    if cleaned.isupper() and len(cleaned) > 6:
        return False
    if not names._looks_like_name(cleaned):
        return False
    return True


def _filter_seeds(
    seeds: list[NameSeed],
    *,
    exclude: set[str] | None,
    batch_size: int,
) -> list[NameSeed]:
    out: list[NameSeed] = []
    seen: set[str] = set()
    excl = {_name_key(x) for x in (exclude or set()) if x}
    for s in seeds:
        n = names.normalize_display_name(s.name)
        if not n or not is_plausible_person_name(n):
            continue
        key = _name_key(n)
        if key in excl or key in seen:
            continue
        seen.add(key)
        out.append(
            NameSeed(
                name=n,
                gender=(s.gender or "").strip().lower(),
                region=(s.region or "").strip(),
                occupation=(s.occupation or "").strip(),
                source=s.source or "llm",
                rationale=(s.rationale or "").strip(),
                qid=(s.qid or "").strip(),
            )
        )
        if len(out) >= batch_size:
            break
    return out


def generate_names_offline(
    *,
    batch_size: int,
    exclude: set[str] | None = None,
    seed: int | None = None,
) -> list[NameSeed]:
    """Deterministic-but-caller-seedable combinatorial Indian name generator."""
    batch_size = max(1, int(batch_size))
    rng = random.Random(seed)
    excl = {_name_key(x) for x in (exclude or set()) if x}
    out: list[NameSeed] = []
    seen: set[str] = set()

    regions = list(_REGIONS)
    # Round-robin regions so batches spread geographically.
    region_order = list(regions)
    rng.shuffle(region_order)

    attempts = 0
    max_attempts = max(batch_size * 40, 200)
    while len(out) < batch_size and attempts < max_attempts:
        attempts += 1
        # Alternate gender for diversity; slight RNG jitter.
        if len(out) % 2 == 0:
            gender = "male" if rng.random() < 0.55 else "female"
        else:
            gender = "female" if out[-1].gender == "male" else "male"
        first = rng.choice(_MALE_FIRST if gender == "male" else _FEMALE_FIRST)
        region = region_order[len(out) % len(region_order)]
        surname = rng.choice(_SURNAMES_BY_REGION[region])
        full = f"{first} {surname}"
        key = _name_key(full)
        if key in excl or key in seen:
            continue
        if not is_plausible_person_name(full):
            continue
        seen.add(key)
        out.append(
            NameSeed(
                name=full,
                gender=gender,
                region=region,
                occupation="",
                source="offline",
                rationale="combinatorial",
            )
        )
    return out


def _strip_json_fences(text: str) -> str:
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
        raw = re.sub(r"\s*```$", "", raw)
    return raw.strip()


def _parse_name_payload(text: str) -> list[dict[str, Any]]:
    """Lenient JSON parse → list of dicts. Never raises."""
    raw = _strip_json_fences(text)
    if not raw:
        return []
    data: Any = None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        try:
            data, _ = json.JSONDecoder().raw_decode(raw)
        except Exception:
            # Try to find a [...] substring.
            start = raw.find("[")
            end = raw.rfind("]")
            if start >= 0 and end > start:
                try:
                    data = json.loads(raw[start : end + 1])
                except Exception:
                    return []
            else:
                return []
    if isinstance(data, dict):
        for key in ("names", "people", "results", "items"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            # Single object?
            if "name" in data:
                data = [data]
            else:
                return []
    if not isinstance(data, list):
        return []
    out: list[dict[str, Any]] = []
    for item in data:
        if isinstance(item, str):
            out.append({"name": item})
        elif isinstance(item, dict) and item.get("name"):
            out.append(item)
    return out


def _compose_namegen_prompt(
    *,
    batch_size: int,
    style_hint: str | None,
    exclude: set[str] | None,
    found_examples: list[str] | None,
) -> str:
    lines = [
        "Generate a JSON array of realistic Indian personal names of people who",
        "are likely to be publicly documented (politicians, actors, athletes,",
        "scientists, businesspeople, writers, musicians, academics, civil",
        "servants, judges, journalists, historical figures).",
        "",
        f"Return exactly {batch_size} objects (or as close as you can).",
        'Each object must have: "name", "gender", "region", "occupation".',
        "Stratify across Indian regions/communities, both genders, and eras.",
        "Use real-looking full names (given name + surname). No organizations,",
        "newspapers, foundations, or brand names.",
        "Reply with JSON only — a bare array, or {\"names\": [...]} — no markdown.",
    ]
    if style_hint:
        lines.append("")
        lines.append(f"Style hint: {style_hint.strip()}")
    if found_examples:
        sample = ", ".join(found_examples[:20])
        lines.append("")
        lines.append(
            "These people were already found — propose genuinely different people "
            f"and plausible variants/relatives/likely co-appearing people: {sample}"
        )
    if exclude:
        sample = ", ".join(sorted(exclude)[:30])
        lines.append("")
        lines.append(f"Do not repeat these names: {sample}")
    lines.append("")
    lines.append("JSON only.")
    return "\n".join(lines)


def generate_names_llm(
    *,
    batch_size: int,
    provider=None,
    style_hint: str | None = None,
    exclude: set[str] | None = None,
    found_examples: list[str] | None = None,
) -> list[NameSeed]:
    """ONE text-only chat completion → NameSeed list. Never raises."""
    batch_size = max(1, int(batch_size))
    if not namegen_enabled():
        return []
    try:
        if provider is None:
            from orchestrator.config import load_provider

            provider = load_provider()
    except Exception:
        return []

    # Optional model override (fall back to summary model / provider default).
    model_override = (
        os.environ.get("IMAGE_HARVEST_NAMEGEN_MODEL")
        or os.environ.get("IMAGE_HARVEST_SUMMARY_MODEL")
        or ""
    ).strip()
    if model_override and hasattr(provider, "model"):
        try:
            provider.model = model_override  # type: ignore[attr-defined]
        except Exception:
            pass

    prompt = _compose_namegen_prompt(
        batch_size=batch_size,
        style_hint=style_hint,
        exclude=exclude,
        found_examples=found_examples,
    )
    # Absolute constraint: never put image bytes / base64 in the prompt.
    if "base64," in prompt.lower() or "data:image" in prompt.lower():
        return []
    try:
        from orchestrator.providers.base import Message

        resp = provider.complete(
            [Message(role="user", content=prompt)],
            tools=None,
            system=(
                "You generate realistic Indian personal names as JSON only. "
                "Never invent organizations or media brands as people. "
                "Never request or describe image pixels."
            ),
        )
        text = (getattr(resp, "content", None) or getattr(resp, "text", None) or "").strip()
    except Exception:
        return []
    if not text:
        return []
    rows = _parse_name_payload(text)
    seeds = [
        NameSeed(
            name=str(r.get("name") or ""),
            gender=str(r.get("gender") or "").strip().lower(),
            region=str(r.get("region") or "").strip(),
            occupation=str(r.get("occupation") or "").strip(),
            source="llm",
            rationale=str(r.get("rationale") or "").strip(),
        )
        for r in rows
    ]
    return _filter_seeds(seeds, exclude=exclude, batch_size=batch_size)


def build_next_batch(
    *,
    batch_size: int | None = None,
    provider=None,
    exclude: set[str] | None = None,
    found: list[str] | None = None,
    force_offline: bool = False,
) -> list[NameSeed]:
    """Try LLM (unless forced offline), fall back to combinatorial offline."""
    n = batch_size if batch_size is not None else namegen_batch_size()
    n = max(1, int(n))
    excl = set(exclude or set())
    if found:
        excl.update(found)

    seeds: list[NameSeed] = []
    if not force_offline and namegen_enabled():
        try:
            seeds = generate_names_llm(
                batch_size=n,
                provider=provider,
                exclude=excl,
                found_examples=list(found or [])[:20],
            )
        except Exception:
            seeds = []

    if len(seeds) < max(1, n // 4):
        # LLM disabled / failed / too thin → offline fill.
        offline = generate_names_offline(
            batch_size=n,
            exclude=excl | {_name_key(s.name) for s in seeds},
        )
        # Prefer offline if LLM returned almost nothing.
        if not seeds:
            seeds = offline
        else:
            seen = {_name_key(s.name) for s in seeds}
            for s in offline:
                if _name_key(s.name) in seen:
                    continue
                seeds.append(s)
                seen.add(_name_key(s.name))
                if len(seeds) >= n:
                    break

    return _filter_seeds(seeds, exclude=excl, batch_size=n)
