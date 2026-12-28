#!/usr/bin/env python3
"""Deterministic fixture generator.

``eval/fixtures.jsonl`` is generated, not hand-maintained: this script is the
source of truth, and ``--check`` proves the committed corpus matches what the
script produces. Everything is synthetic by construction:

* senders use RFC 2606 reserved domains (``example.com/org/net``);
* IPs use RFC 5737 documentation ranges;
* names are obviously fictional;
* no credential-shaped strings, no real organisations.

The corpus is stratified across five sources and five categories, and includes
near-duplicates, multilingual subjects and boundary cases (empty body, maximum
body, maximum labels) so the eval measures more than the happy path.

    python eval/build_fixtures.py           # rewrite eval/fixtures.jsonl
    python eval/build_fixtures.py --check   # fail if the file drifted
    python eval/build_fixtures.py --freeze  # new immutable fixtures_v1 snapshot

``--freeze`` writes ``eval/fixtures_v1.jsonl`` plus a manifest with its SHA-256,
so "accuracy on v1" stays falsifiable after the corpus moves on. ``--check``
also verifies the frozen snapshot still matches its manifest.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
from collections import Counter
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_PATH = REPO_ROOT / "eval" / "fixtures.jsonl"
BASE_PATH = REPO_ROOT / "eval" / "fixtures_base.jsonl"
FROZEN_PATH = REPO_ROOT / "eval" / "fixtures_v1.jsonl"
MANIFEST_PATH = REPO_ROOT / "eval" / "fixtures_v1.manifest.json"
FROZEN_VERSION = 1
SEED = 20261228

SOURCES = ("zoho", "outlook", "github", "luma", "icloud")
CATEGORIES = ("urgent_action", "event_invite", "repo_alert", "digest", "ignore")

SENDERS = {
    "zoho": ["ops@example.com", "support@example.org", "alerts@example.net"],
    "outlook": ["oncall@example.com", "manager@example.org", "security@example.net"],
    "github": ["notifications@example.com", "actions@example.org", "dependabot@example.net"],
    "luma": ["calendar@example.com", "events@example.org", "host@example.net"],
    "icloud": ["no-reply@example.com", "alerts@example.org", "notifications@example.net"],
}

# Phrase banks are written as *content*, not as copies of the rule vocabulary:
# each fixture reads like a real message that happens to belong to a category.
BANK: dict[str, dict[str, Any]] = {
    "urgent_action": {
        "subject": [
            "[SEV1] payments API returning 500s from 192.0.2.44",
            "Production is down for checkout",
            "Incident opened: data loss risk on in-flight orders",
            "Customer-facing outage: error budget exhausted",
            "Critical incident: payment data exposed",
            "Incident: rollback failed, on-call paged twice",
            "Incident: all requests failing with 5xx, decision needed now",
            "Data loss reported for orders created after 09:10 UTC",
        ],
        "body": [
            "Checkout is failing for every region. Rollback is ready but we are seeing failed payment retries and data loss risk. Incident opened by the on-call engineer.",
            "The primary endpoint returns 5xx for 40% of requests since the deploy. Incident opened; error budget is burning and the on-call owner is paged for a rollback decision.",
            "Customer payment data is exposed after the deploy; a breach is being contained against 198.51.100.23. Security incident channel is open and we need a decision in the hour.",
            "Database failover did not complete. In-flight orders are at risk of data loss and customers see timeouts. Incident commander has been paged.",
            "Build promotion blocked: the release candidate crashes under load and the error rate is climbing. Need a decision from the on-call owner in ten minutes.",
        ],
        "priority": "high",
    },
    "event_invite": {
        "subject": [
            "Invite: platform review, Thursday 16:00",
            "Calendar invite: architecture sync",
            "You are invited to the robotics meetup",
            "RSVP required: quarterly planning session",
            "Webinar invite: scaling agent meshes",
            "Join us for the design review on Friday",
        ],
        "body": [
            "You are invited to the platform review. Agenda and dial-in are attached; RSVP by Wednesday so we can size the room.",
            "Calendar hold added for the architecture sync on Thursday at 16:00. The agenda covers the mesh rollout and the new queue.",
            "Join us for the robotics meetup next Tuesday. Talks start at 18:00 with a demo session afterwards; the calendar link is in the invite.",
            "Quarterly planning session is booked for Friday 10:00. Please RSVP and add your topics to the agenda document.",
            "Webinar invite: scaling agent meshes. The session runs 45 minutes on Wednesday and the recording will be shared with attendees.",
            "Design review is scheduled for Friday 14:00 in the small room. Agenda: prefilter rules, retry policy, dashboard panels.",
        ],
        "priority": "medium",
    },
    "repo_alert": {
        "subject": [
            "[acme-labs/widget] CI failed on main",
            "Pull request #482 review requested",
            "Merge conflict on release branch",
            "Workflow run failed: build failed on main",
            "Dependabot raised a security advisory",
            "New release tag v2.4.0 published",
            "Changes requested on your pull request",
        ],
        "body": [
            "The workflow run failed on branch main after the dependency bump. Build failed at the test step; the logs are attached to the workflow run.",
            "A pull request touching the router needs your review. Changes requested by two reviewers so far and a merge conflict to resolve.",
            "Dependabot opened a security advisory for a transitive dependency. Upgrade the package or pin it before the next release tag.",
            "Continuous integration is red on main: the build failed during the packaging step. Re-run the workflow after fixing the lockfile.",
            "Release tag v2.4.0 was published. The changelog lists three fixes and one breaking change in the commit history.",
            "A merge conflict blocks the release branch. Resolve it in the pull request and request a fresh review.",
        ],
        "priority": "medium",
    },
    "digest": {
        "subject": [
            "Weekly digest - issue #42",
            "Newsletter: top stories this week",
            "Monthly roundup of platform news",
            "Reading list: curated engineering links",
            "This week in AI, volume 12",
            "Recap: conference talks and summaries",
        ],
        "body": [
            "Top stories this week: three posts on evaluation harnesses, a curated reading list, and a summary of the release. Unsubscribe at any time.",
            "This month's roundup covers the newsletter archive, the reading list, and the top stories from the community. Unsubscribe preferences are in the footer.",
            "Issue #42 of the weekly digest is live. Highlights include a conference recap, a curated link set, and the summary of last week's changes.",
            "Curated engineering links for the week: observability, queue design, and a reading list of five papers. Newsletter archive linked below.",
            "Volume 12 of This Week in AI: research summaries, a roundup of releases, and the top stories readers clicked. Unsubscribe any time.",
            "Conference recap with talk summaries, slides, and a curated reading list. The next newsletter issue lands on Monday.",
        ],
        "priority": "low",
    },
    "ignore": {
        "subject": [
            "50% off - limited time offer",
            "You accepted your invitation",
            "Ticket confirmation: see you there",
            "Act now: promotion ends tonight",
            "Automated notification: do not reply",
            "You declined the invitation",
        ],
        "body": [
            "Limited time only: 50% off the annual plan. Act now, this promotion ends tonight. Do not reply to this automated notification.",
            "You accepted your invitation to the community meetup. Ticket confirmation is attached; see you there. This is an automated notification.",
            "You declined the invitation to the workshop. No action is required; this no-reply address is not monitored.",
            "Buy now and save: promotion pricing is available for 48 hours. Do not reply to this automated notification, unsubscribe in preferences.",
            "Your ticket confirmation for the conference is attached. See you there. This automated notification comes from a no-reply address.",
            "Spam-shaped promotional blast: huge discount, limited time, unconditional offer. Unsubscribe preferences at the footer.",
        ],
        "priority": "low",
    },
}

MULTILINGUAL_SUBJECTS = {
    "urgent_action": ["उत्पादन बंद है", "Produktionsausfall", "本番環境がダウン", "Incident de production"],
    "event_invite": ["आमंत्रण: समीक्षा बैठक", "Einladung: Architektur-Review", "招待: デザインレビュー", "Invitation : revue"],
    "repo_alert": ["CI が失敗しました", "Build-Fehler auf main", "CI échoue sur main", "CI పరాజయం"],
    "digest": ["साप्ताहिक डाइजेस्ट", "Wöchentliche Zusammenfassung", "週次ダイジェスト", "Résumé hebdomadaire"],
    "ignore": ["सीमित समय की पेशकश", "Zeitlich begrenztes Angebot", "期間限定のお知らせ", "Offre à durée limitée"],
}

# Contexts are deliberately category-neutral: a suffix must not smuggle in
# vocabulary from another category, or the fixture labels stop meaning anything.
CONTEXTS = [
    "Region: eu-west-1.",
    "Forwarded from the shared inbox.",
    "Generated at 09:00 UTC.",
    "Figures cover the last 24 hours.",
    "Follow-up to yesterday's thread.",
]


def _event(
    source: str,
    category: str,
    index: int,
    *,
    subject: str | None = None,
    body: str | None = None,
    labels: list[str] | None = None,
    fixture_id: str | None = None,
) -> dict[str, Any]:
    bank = BANK[category]
    sender = SENDERS[source][index % len(SENDERS[source])]
    return {
        "id": fixture_id or f"{source}-{category.replace('_', '-')}-{index:02d}",
        "expected_category": category,
        "expected_priority": bank["priority"],
        "difficulty": "clear",
        "notes": f"Synthetic {category} example delivered through {source}.",
        "event": {
            "source": source,
            "event_id": f"fixture-{source}-{category}-{index:02d}",
            "sender": sender,
            "subject": subject if subject is not None else bank["subject"][index % len(bank["subject"])],
            "body": body if body is not None else bank["body"][index % len(bank["body"])],
            "labels": labels or [],
        },
    }


def _base_fixtures() -> list[dict[str, Any]]:
    """The original 30 hand-written fixtures, frozen in ``fixtures_base.jsonl``.

    Reading the *generated* file as the base would make the generator grow its
    own output on every run; this file is the anchor and is never rewritten.
    """
    return [json.loads(line) for line in BASE_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]


def build() -> list[dict[str, Any]]:
    rng = random.Random(SEED)
    fixtures = _base_fixtures()
    used_fingerprints = {
        (fixture["event"]["source"], fixture["event"]["sender"], fixture["event"]["subject"], fixture["event"]["body"])
        for fixture in fixtures
    }

    def add(fixture: dict[str, Any]) -> bool:
        key = (
            fixture["event"]["source"],
            fixture["event"]["sender"],
            fixture["event"]["subject"],
            fixture["event"]["body"],
        )
        if key in used_fingerprints:
            return False
        used_fingerprints.add(key)
        fixtures.append(fixture)
        return True

    # --- stratified bulk: 24 per category, spread across sources ------------- #
    per_category = 24
    for category in CATEGORIES:
        for slot in range(per_category):
            source = SOURCES[slot % len(SOURCES)]
            subject = BANK[category]["subject"][(slot + len(source)) % len(BANK[category]["subject"])]
            body = BANK[category]["body"][(slot * 2 + 1) % len(BANK[category]["body"])]
            context = CONTEXTS[(slot + len(category)) % len(CONTEXTS)]
            add(_event(source, category, slot, subject=subject, body=f"{body} {context}"))

    # --- multilingual subjects, English bodies (15) -------------------------- #
    for offset, category in enumerate(CATEGORIES * 3):
        source = SOURCES[offset % len(SOURCES)]
        subjects = MULTILINGUAL_SUBJECTS[category]
        subject = subjects[offset % len(subjects)]
        body = BANK[category]["body"][offset % len(BANK[category]["body"])]
        fixture = _event(
            source,
            category,
            offset,
            subject=subject,
            body=body,
            fixture_id=f"multilingual-{category.replace('_', '-')}-{offset:02d}",
        )
        fixture["difficulty"] = "multilingual"
        fixture["notes"] = "Subject is non-English; the body carries the signal."
        add(fixture)

    # --- boundary cases (12) ------------------------------------------------- #
    boundaries = [
        _event("zoho", "urgent_action", 90, subject="[SEV1] production outage", body="", fixture_id="boundary-empty-body"),
        _event(
            "outlook",
            "digest",
            90,
            subject="Weekly digest - issue #91",
            body="Top stories this week. Unsubscribe at any time. " + ("Background notes. " * 900),
            fixture_id="boundary-max-body",
        ),
        _event(
            "github",
            "repo_alert",
            90,
            subject="[acme-labs/widget] CI failed on main",
            body="Workflow run failed on branch main.",
            labels=[f"area-{index}" for index in range(20)],
            fixture_id="boundary-max-labels",
        ),
        _event(
            "luma",
            "event_invite",
            90,
            subject="Invite: platform review — 10:00 (CET) — room 192.0.2.10",
            body="You are invited to the platform review. Agenda: roadmap, demo, Q&A.",
            fixture_id="boundary-long-subject",
        ),
        _event("icloud", "ignore", 90, subject="Promo", body="Free trial", fixture_id="boundary-short-fields"),
        _event(
            "zoho",
            "digest",
            91,
            subject="साप्ताहिक डाइजेस्ट — अंक 7",
            body="Top stories this week, a curated reading list, and the newsletter archive. Unsubscribe at any time.",
            fixture_id="boundary-unicode-subject",
        ),
        _event("outlook", "urgent_action", 91, subject="[SEV1] outage confirmed on 203.0.113.77", body="Incident opened. Data loss risk."),
        _event("github", "repo_alert", 91, subject="PR #77 changes requested", body="Two reviewers requested changes; a merge conflict remains."),
        _event("luma", "event_invite", 91, subject="RSVP: webinar invite", body="Join us for the webinar; RSVP by Monday."),
        _event("icloud", "ignore", 91, subject="You declined the invitation", body="No action required. This no-reply address is not monitored."),
        _event("zoho", "digest", 92, subject="Newsletter: issue #43", body="Top stories this week and a summary of releases."),
        _event("outlook", "event_invite", 92, subject="Calendar invite: on-call handover", body="Calendar hold at 09:30; agenda attached."),
    ]
    for fixture in boundaries[:4]:
        fixture["difficulty"] = "boundary"
    for fixture in boundaries[4:]:
        fixture["difficulty"] = "boundary"
        fixture["notes"] = "Boundary case: short, unicode-heavy or minimal signal."
    for fixture in boundaries:
        add(fixture)

    # --- near-duplicates (10): same event id, mutated whitespace/case -------- #
    duplicates = [
        ("zoho", "urgent_action"),
        ("github", "repo_alert"),
        ("luma", "event_invite"),
        ("outlook", "digest"),
        ("icloud", "ignore"),
    ]
    for offset, (source, category) in enumerate(duplicates):
        base_id = f"fixture-near-dup-{offset:02d}"
        base_body = BANK[category]["body"][0]
        variants = [
            f"{base_body}  Follow-up to yesterday's thread.",
            f"{base_body.upper()}\nFollow-up  to yesterday's thread.",
        ]
        for variant_index, variant in enumerate(variants):
            fixture = _event(
                source,
                category,
                offset,
                subject=BANK[category]["subject"][0],
                body=variant,
                fixture_id=f"near-duplicate-{offset:02d}-{variant_index}",
            )
            fixture["event"]["event_id"] = base_id
            fixture["difficulty"] = "near-duplicate"
            fixture["notes"] = "Only whitespace/case differs from its twin; must dedupe to one model call."
            add(fixture)

    rng.shuffle(fixtures)
    return fixtures


def sha256(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def render(fixtures: list[dict[str, Any]]) -> str:
    return "\n".join(json.dumps(fixture, ensure_ascii=False) for fixture in fixtures) + "\n"


def check_frozen() -> bool:
    """The frozen snapshot must exist, match its manifest, and stay immutable."""
    if not FROZEN_PATH.exists() or not MANIFEST_PATH.exists():
        print("missing eval/fixtures_v1.jsonl or its manifest", file=sys.stderr)
        return False
    frozen = FROZEN_PATH.read_text(encoding="utf-8")
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    if sha256(frozen) != manifest["sha256"]:
        print("eval/fixtures_v1.jsonl does not match its manifest SHA-256", file=sys.stderr)
        return False
    lines = [line for line in frozen.splitlines() if line.strip()]
    if len(lines) != manifest["count"]:
        print(f"frozen snapshot has {len(lines)} cases, manifest says {manifest['count']}", file=sys.stderr)
        return False
    print(f"frozen snapshot intact (v{manifest['version']}, {manifest['count']} cases, sha256 {manifest['sha256'][:12]})")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate eval/fixtures.jsonl deterministically.")
    parser.add_argument("--check", action="store_true", help="fail if the committed corpus differs")
    parser.add_argument(
        "--freeze",
        action="store_true",
        help="write eval/fixtures_v1.jsonl + manifest (immutable snapshot for reporting)",
    )
    args = parser.parse_args(argv)

    fixtures = build()
    payload = render(fixtures)
    existing = FIXTURES_PATH.read_text(encoding="utf-8") if FIXTURES_PATH.exists() else ""

    if args.check:
        if payload != existing:
            print("eval/fixtures.jsonl is out of date; run python eval/build_fixtures.py", file=sys.stderr)
            return 1
        if not check_frozen():
            return 1
        print(f"fixtures up to date ({len(fixtures)} cases)")
        return 0

    if args.freeze:
        if FROZEN_PATH.exists():
            print(
                "eval/fixtures_v1.jsonl already exists; bump FROZEN_VERSION instead of overwriting",
                file=sys.stderr,
            )
            return 1
        FROZEN_PATH.write_text(payload, encoding="utf-8")
        MANIFEST_PATH.write_text(
            json.dumps(
                {
                    "version": FROZEN_VERSION,
                    "count": len(fixtures),
                    "sha256": sha256(payload),
                    "seed": SEED,
                    "generator": "eval/build_fixtures.py",
                    "note": "Frozen snapshot: report accuracy against this hash, not against the moving corpus.",
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        print(f"froze {len(fixtures)} cases to eval/fixtures_v1.jsonl (sha256 {sha256(payload)[:12]})")
        return 0

    FIXTURES_PATH.write_text(payload, encoding="utf-8")
    by_category = Counter(fixture["expected_category"] for fixture in fixtures)
    by_source = Counter(fixture["event"]["source"] for fixture in fixtures)
    print(f"wrote {len(fixtures)} fixtures to {FIXTURES_PATH.relative_to(REPO_ROOT)}")
    print(f"  categories: {dict(sorted(by_category.items()))}")
    print(f"  sources:    {dict(sorted(by_source.items()))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
