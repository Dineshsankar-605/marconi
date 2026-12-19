"""Seed offline_cache.db with curated general-knowledge Gemtext showcase entries.

Usage:
    python seed_cache.py          # insert any missing seed packs (keeps live entries)
    python seed_cache.py --reset  # delete the database and rebuild it from scratch

All database access goes through cache.py. Payloads are stored without the
"> source:" footer; the server adds it at response time.
"""

from __future__ import annotations

import argparse
import os
import sys

import cache

# (query, source_ref, gemtext). Text written for this project; source_ref names the
# authority the facts were checked against.
SEED_PACKS: list[tuple[str, str, str]] = [
    (
        "what is the gemini protocol",
        "geminiprotocol.net specification",
        "# Gemini protocol\n"
        "Gemini is a small internet protocol for text documents, designed in 2019 as a "
        "lighter alternative to the web.\n"
        "* Every request is one URL over TLS on port 1965.\n"
        "* The reply is a two-digit status, a short meta line, then the body.\n"
        "* Pages use Gemtext: headings, links, bullets, quotes, and preformatted text.\n"
        "* No cookies, scripts, or inline images, so pages stay a few kilobytes.\n"
        "* One request per connection keeps clients and servers simple.\n"
        "Popular clients include Lagrange and Amfora.",
    ),
    (
        "how does photosynthesis work",
        "Encyclopaedia Britannica",
        "# Photosynthesis\n"
        "Plants, algae, and some bacteria turn light into chemical energy.\n"
        "* Chlorophyll in chloroplasts absorbs mostly red and blue light.\n"
        "* Light reactions split water, release oxygen, and make ATP and NADPH.\n"
        "* The Calvin cycle uses that energy to fix carbon dioxide into sugar.\n"
        "* Overall: 6 CO2 + 6 H2O + light gives C6H12O6 + 6 O2.\n"
        "Nearly all oxygen in the air and most food chains depend on this process.",
    ),
    (
        "what causes the seasons",
        "NASA Space Place",
        "# Why seasons happen\n"
        "Seasons come from the tilt of Earth's axis, about 23.4 degrees, not from its "
        "distance to the Sun.\n"
        "* When a hemisphere tilts toward the Sun, sunlight hits it more directly and "
        "days are longer: summer.\n"
        "* When it tilts away, light arrives at a low angle and days are short: winter.\n"
        "* The two hemispheres have opposite seasons.\n"
        "* Earth is actually closest to the Sun in early January.",
    ),
    (
        "why is the sky blue",
        "NOAA / NASA",
        "# Why the sky is blue\n"
        "Sunlight contains every color. Air molecules scatter short wavelengths far more "
        "than long ones, an effect called Rayleigh scattering.\n"
        "* Blue light, around 450 nm, scatters about 5 times more than red light.\n"
        "* Scattered blue light reaches your eyes from every part of the sky.\n"
        "* Violet scatters even more, but sunlight has less of it and eyes are less "
        "sensitive to it.\n"
        "* At sunset light crosses more air, blue is scattered away, and reds remain.",
    ),
    (
        "how does gps work",
        "GPS.gov",
        "# How GPS works\n"
        "GPS is a network of about 31 satellites run by the US Space Force.\n"
        "* Each satellite broadcasts its position and a precise atomic-clock time.\n"
        "* A receiver measures how long each signal took to arrive.\n"
        "* Travel time times the speed of light gives the distance to each satellite.\n"
        "* With 4 or more satellites the receiver solves for position and its own clock "
        "error.\n"
        "Typical phone accuracy is about 5 meters in open sky. The receiver only listens; "
        "it never transmits.",
    ),
    (
        "how do vaccines work",
        "WHO",
        "# How vaccines work\n"
        "A vaccine trains the immune system to recognize a germ without causing the "
        "disease.\n"
        "* It contains a harmless piece, a weakened or inactivated form, or instructions "
        "such as mRNA for one protein.\n"
        "* Immune cells learn its shape and make antibodies and T cells.\n"
        "* Memory cells remain, so a later real infection is stopped quickly.\n"
        "* Some vaccines need boosters to keep protection strong.\n"
        "When most people are immune, spread slows and those who cannot be vaccinated are "
        "protected too.",
    ),
    (
        "what is machine learning",
        "Stanford CS229 notes",
        "# Machine learning\n"
        "Machine learning builds programs that improve at a task by learning patterns "
        "from data instead of following hand-written rules.\n"
        "* Supervised learning fits labeled examples, such as spam or not spam.\n"
        "* Unsupervised learning finds structure, such as clusters, in unlabeled data.\n"
        "* Reinforcement learning learns actions from rewards.\n"
        "* A model is trained by adjusting parameters to reduce error on training data.\n"
        "Good models are tested on data they have not seen to check that they generalize.",
    ),
    (
        "how does https encryption work",
        "RFC 8446 (TLS 1.3)",
        "# HTTPS encryption\n"
        "HTTPS is HTTP sent inside a TLS connection.\n"
        "* The client and server run a handshake; TLS 1.3 needs one round trip.\n"
        "* They agree on a shared secret with ephemeral Diffie-Hellman key exchange.\n"
        "* The server proves its identity with a certificate signed by a trusted "
        "authority.\n"
        "* Data is then encrypted and integrity-checked with a fast cipher such as "
        "AES-GCM or ChaCha20-Poly1305.\n"
        "Fresh keys per session mean a stolen server key cannot decrypt past traffic.",
    ),
    (
        "how do black holes form",
        "NASA Science",
        "# Black holes\n"
        "A black hole is a region where gravity is so strong that not even light can "
        "escape.\n"
        "* Stellar black holes form when a star of roughly 20 or more solar masses runs "
        "out of fuel and its core collapses.\n"
        "* The collapse often triggers a supernova that blows off the outer layers.\n"
        "* The boundary of no return is the event horizon.\n"
        "* Supermassive black holes, millions to billions of solar masses, sit at the "
        "centers of most large galaxies.",
    ),
    (
        "what is compound interest",
        "US SEC Investor.gov",
        "# Compound interest\n"
        "Compound interest is interest earned on both the original amount and the "
        "interest already added.\n"
        "* Formula: A = P x (1 + r/n)^(n x t).\n"
        "* P is the principal, r the yearly rate, n compounding periods per year, t "
        "years.\n"
        "* Example: 1,000 at 5% compounded yearly is about 1,629 after 10 years.\n"
        "* Rule of 72: divide 72 by the rate to estimate years to double.\n"
        "It works the same way against you on debt such as credit cards.",
    ),
]


def ensure_seeded(db_path: str | None = None) -> int:
    """Create the schema and insert any missing seed packs. Live entries are untouched."""
    cache.init_cache(db_path)
    present = {entry.query_key for entry in cache.get_cached_entries(cache.SEED_PACK, db_path=db_path)}
    inserted = 0
    for query, source_ref, payload in SEED_PACKS:
        if cache.query_key(query) in present:
            continue
        if cache.save_to_cache(
            query, payload, source_type=cache.SEED_PACK, source_ref=source_ref, db_path=db_path
        ):
            inserted += 1
        else:
            print(f"[!] Seed pack rejected by cache validation: {query!r}", flush=True)
    return inserted


def seed_database(reset: bool = False, db_path: str | None = None) -> int:
    """Insert missing seed packs; with ``reset=True`` delete the database first."""
    if reset:
        path = db_path if db_path is not None else cache.DB_PATH
        for suffix in ("", "-wal", "-shm"):
            target = f"{path}{suffix}"
            if os.path.exists(target):
                os.remove(target)
                print(f"Removed {target}", flush=True)
    return ensure_seeded(db_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Seed the Gemini 2G search cache.")
    parser.add_argument("--reset", action="store_true", help="delete and rebuild the database")
    args = parser.parse_args(argv)
    inserted = seed_database(reset=args.reset)
    total = cache.count_seed_packs()
    print(f"Inserted {inserted} seed pack(s); {total} seed pack(s) in {cache.DB_PATH}.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
