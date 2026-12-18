"""
SeaLite - Verified Maritime Emergency Offline Pack Seeder
Wipes stale cache entries and populates offline_cache.db with 15 source-cited
maritime survival guides (IMO / SOLAS / COLREGs / USCG / ICG / AHA / WHO / ARC).
"""

import os
import sqlite3
import time

DB_PATH = "offline_cache.db"

MARITIME_PACKS: list[tuple[str, str, str]] = [
    (
        "/ask mayday pan-pan securite vhf radio procedure",
        "IMO / ITU Radio Regs Art. 47",
        (
            "VHF MAYDAY & DISTRESS RADIO PROCEDURE\n"
            "1. DSC Alert: Lift red DISTRESS cover, hold 5 sec (alerts Ch 70 / 156.525 MHz, auto-switches to Ch 16).\n"
            "2. Voice (Ch 16 / 156.8 MHz, HI 25W): Speak slowly:\n"
            "   - MAYDAY, MAYDAY, MAYDAY.\n"
            "   - THIS IS [Vessel Name] x3 + MMSI.\n"
            "   - MAYDAY [Vessel Name]. Position (Lat/Long or bearing/distance).\n"
            "   - Nature of distress, assistance needed, Persons on Board (POB), vessel description. OVER.\n"
            "3. Wait 10 sec; repeat until acknowledged.\n"
            "4. Priority: MAYDAY = grave/imminent danger; PAN-PAN = urgent safety/mechanical; SECURITE = weather/nav warning.\n"
            "DO NOT use Ch 16 for routine chat. Always listen 2 sec before transmitting.\n"
            "SOURCE: IMO / ITU Art. 47\r\n.\r\n"
        ),
    ),
    (
        "/ask international maritime distress frequencies gmdss",
        "IMO GMDSS / 47 CFR 80.1077",
        (
            "INTERNATIONAL MARITIME DISTRESS FREQUENCIES (GMDSS)\n"
            "1. VHF Voice Distress & Calling: Channel 16 (156.8 MHz).\n"
            "2. VHF DSC Automated Alerting: Channel 70 (156.525 MHz).\n"
            "3. MF Voice Distress: 2182 kHz | MF DSC: 2187.5 kHz.\n"
            "4. HF DSC: 4207.5, 6312, 8414.5, 12577, 16804.5 kHz.\n"
            "5. Satellite EPIRB: 406.0 MHz (121.5 MHz local homing).\n"
            "6. Maritime Safety Info (NAVTEX): 518 kHz (English).\n"
            "7. Search & Rescue Radar Transponder (SART): 9 GHz (9200-9500 MHz).\n"
            "8. SAR Aircraft On-Scene: 121.5 / 123.1 MHz, 3023 / 4125 / 5680 kHz.\n"
            "DO NOT transmit test alerts on live distress channels.\n"
            "SOURCE: IMO GMDSS / 47 CFR 80.1077\r\n.\r\n"
        ),
    ),
    (
        "/ask india coast guard mrcc sar emergency contacts",
        "Indian Coast Guard (ICG)",
        (
            "INDIAN COAST GUARD MARITIME SAR CONTACTS (24x7)\n"
            "1. National Maritime SAR Toll-Free (works from mobile near coast): 1554.\n"
            "2. MRCC Chennai (East Coast): +91-44-25395018 / +91-44-29550140 | mrcc-east@indiancoastguard.nic.in.\n"
            "3. MRCC Mumbai (West Coast): +91-22-24388065 / +91-22-24383146 | mrcc-west@indiancoastguard.nic.in.\n"
            "4. MRCC Sri Vijaya Puram / Port Blair (A&N): +91-3192-242948 | ops-an@indiancoastguard.nic.in.\n"
            "5. On-water radio: VHF Ch 16 (156.8 MHz) / DSC Ch 70.\n"
            "6. Report: Vessel name/MMSI, Lat/Long, distress type, POB, hull color.\n"
            "VERIFY local coastal MRCC numbers before departure.\n"
            "SOURCE: Indian Coast Guard\r\n.\r\n"
        ),
    ),
    (
        "/ask maritime visual distress signals flares colregs",
        "IMO COLREGs Annex IV",
        (
            "MARITIME VISUAL & SOUND DISTRESS SIGNALS (COLREGs ANNEX IV)\n"
            "1. Red Parachute Rocket: Long-range night/day (>=300 m altitude, >=40 sec burn).\n"
            "2. Red Hand Flare: Close-range pinpointing, best at night (>=60 sec); hold downwind over water.\n"
            "3. Orange Smoke: DAYLIGHT ONLY when rescuers/aircraft are visible (>=180 sec).\n"
            "4. Arm Signal: Slowly & repeatedly raise and lower outstretched arms to each side.\n"
            "5. Other Signals: Morse SOS (... --- ...), continuous foghorn, Intl Code flags N over C, EPIRB.\n"
            "DO NOT fire flares at aircraft or waste flares when no rescuer is in sight. White flares are NOT distress signals.\n"
            "SOURCE: IMO COLREGs Annex IV\r\n.\r\n"
        ),
    ),
    (
        "/ask man overboard mob immediate recovery actions",
        "USCG / IMO IAMSAR",
        (
            "MAN OVERBOARD (MOB) IMMEDIATE ACTIONS\n"
            "1. Shout 'MAN OVERBOARD - PORT/STARBOARD!' immediately.\n"
            "2. Throw lifebuoy, floating smoke/light marker, and flotation toward victim.\n"
            "3. Assign ONE dedicated spotter to point continuously - never take eyes off victim.\n"
            "4. Press GPS/DSC MOB button to lock exact position.\n"
            "5. Helm: Turn rudder FULL TOWARD side victim fell to kick propeller clear (Anderson turn if visible; Williamson turn if out of sight/night).\n"
            "6. Approach slowly from leeward, shift engine to NEUTRAL before final contact.\n"
            "7. Recover victim HORIZONTALLY if cold-water immersed to prevent cardiac arrest.\n"
            "DO NOT jump in without a harness/tether.\n"
            "SOURCE: USCG / IMO IAMSAR\r\n.\r\n"
        ),
    ),
    (
        "/ask abandon ship and life raft survival procedure",
        "IMO SOLAS Ch. III",
        (
            "ABANDON SHIP & LIFE RAFT SURVIVAL\n"
            "1. Abandon ONLY on Master's explicit order - your vessel is usually the safest lifeboat.\n"
            "2. Send MAYDAY / activate 406 MHz EPIRB & SART. Grab ditch bag, handheld VHF, water.\n"
            "3. Wear warm wool/layered clothes + lifejacket/immersion suit.\n"
            "4. If jumping: Hold lifejacket down with one arm, pinch nose/cover mouth with other, legs straight & ankles crossed, jump feet first (windward side ONLY if burning oil on water).\n"
            "5. Inside raft: Cut painter, deploy sea anchor, bail dry, close canopy, take anti-seasickness pill immediately to prevent dehydration from vomiting.\n"
            "DO NOT drink seawater or swim away from raft.\n"
            "SOURCE: IMO SOLAS LSA Code\r\n.\r\n"
        ),
    ),
    (
        "/ask life raft drinking water rationing and seawater safety",
        "IMO SOLAS / USCG",
        (
            "LIFE RAFT WATER RATIONING & SEAWATER SAFETY\n"
            "1. First 24 Hours: Issue NO drinking water (except to injured/sick) - body retains initial hydration.\n"
            "2. After 24 Hours: Ration ~500 mL (1 pint) per person/day in 3 small sips (morning, noon, evening); hold in mouth before swallowing.\n"
            "3. Rainwater Collection: Flush salt off raft canopy first - DISCARD initial salty runoff, then collect.\n"
            "4. Reduce Sweating: Stay shaded under canopy, avoid exertion, dampen outer clothes with seawater in extreme heat.\n"
            "5. Avoid eating dry protein rations if water is scarce (digestion consumes body water).\n"
            "DO NOT drink seawater, urine, or alcohol - seawater causes rapid kidney failure and death.\n"
            "SOURCE: IMO SOLAS / USCG\r\n.\r\n"
        ),
    ),
    (
        "/ask cold water immersion hypothermia help huddle rewarming",
        "IMO MSC.1/Circ.1185",
        (
            "COLD WATER IMMERSION & HYPOTHERMIA\n"
            "1. Cold Shock (0-3 min): Stay still, float with lifejacket, focus on controlling breathing - do NOT panic-swim.\n"
            "2. Conserve Heat: Alone = H.E.L.P. posture (knees up, arms crossed over chest). Group = HUDDLE chest-to-chest.\n"
            "3. Rescue: Lift survivor HORIZONTALLY - vertical lifting can trigger fatal cardiac arrest.\n"
            "4. Rewarming: Move to warm shelter, gently remove wet clothes, insulate head (not face), neck, trunk, feet with dry blankets/plastic.\n"
            "5. Give warm sweet drinks ONLY if fully conscious and alert.\n"
            "DO NOT rub limbs, force exercise, give alcohol, or apply direct scalding heat.\n"
            "SOURCE: IMO MSC.1/Circ.1185\r\n.\r\n"
        ),
    ),
    (
        "/ask drowning rescue and adult cpr resuscitation steps",
        "AHA 2025 BLS / ILS",
        (
            "DROWNING RESCUE & ADULT CPR (AHA 2025)\n"
            "1. Ensure rescuer safety; remove victim from water ASAP onto firm flat surface. Call SAR/EMS & get AED.\n"
            "2. Check responsiveness & normal breathing. Open airway (head-tilt chin-lift; jaw-thrust if diving/spinal trauma).\n"
            "3. Drowning is hypoxic arrest: Give 2 to 5 initial rescue breaths (1 sec each, watch for chest rise) FIRST.\n"
            "4. Chest Compressions: Center of chest (lower sternum), 100-120/min, depth 5-6 cm (2-2.4 in), allow full recoil.\n"
            "5. Cycle: 30 compressions to 2 rescue breaths. Dry chest and apply AED as soon as available.\n"
            "6. Expect vomiting - roll briefly onto side to clear airway, then resume CPR immediately.\n"
            "DO NOT attempt abdominal thrusts to expel water from lungs.\n"
            "SOURCE: AHA 2025 Guidelines / ILS\r\n.\r\n"
        ),
    ),
    (
        "/ask shipboard fire fighting engine room electrical oil fire",
        "IMO SOLAS Ch. II-2",
        (
            "SHIPBOARD & ENGINE ROOM FIRE RESPONSE\n"
            "1. Raise alarm immediately ('FIRE, FIRE, FIRE' + exact compartment). Muster crew.\n"
            "2. If smoke/heat comes from behind a CLOSED door: DO NOT OPEN IT - isolate compartment & await Fire Party.\n"
            "3. Cut ventilation dampers, shut fuel quick-closing valves, isolate electrical circuits.\n"
            "4. Extinguisher Match: Class A (wood/cloth) = water/foam; Class B (fuel/oil) = foam/CO2/dry powder; Class C (electrical) = CO2/dry powder.\n"
            "5. Boundary Cooling: Cool adjacent bulkheads with water spray.\n"
            "6. Fixed CO2 System: Evacuate and headcount ALL personnel before release.\n"
            "DO NOT use water jet on oil/fuel fires or energized electrical equipment (electrocution/spread risk).\n"
            "SOURCE: IMO SOLAS Ch. II-2\r\n.\r\n"
        ),
    ),
    (
        "/ask tropical cyclone hurricane vessel avoidance at sea",
        "NOAA / IMO Mariner Guide",
        (
            "TROPICAL CYCLONE AVOIDANCE AT SEA\n"
            "1. Monitor NAVTEX (518 kHz), IMD/NOAA bulletins; plot storm track + 1-2-3 danger rule.\n"
            "2. Northern Hemisphere (Bay of Bengal / Arabian Sea):\n"
            "   - Right of storm track = DANGEROUS SEMICIRCLE (winds veer clockwise, strongest seas). Put wind on STARBOARD BOW, make best safe speed away.\n"
            "   - Left of storm track = NAVIGABLE SEMICIRCLE (winds back counter-clockwise). Put wind on STARBOARD QUARTER, run away from track.\n"
            "3. Southern Hemisphere: Reverse sides (Left = Dangerous, wind on port bow; Right = Navigable, wind on port quarter).\n"
            "4. Secure all hatches, cargo, watertight doors, and loose deck gear early.\n"
            "DO NOT try to outrun a cyclone across its forward path.\n"
            "SOURCE: NOAA / IMO Mariner's Guide\r\n.\r\n"
        ),
    ),
    (
        "/ask severe bleeding direct pressure and tourniquet steps",
        "American Red Cross",
        (
            "LIFE-THREATENING BLEEDING & TOURNIQUET\n"
            "1. Protect yourself (gloves if ready) and expose wound to find bleeding source.\n"
            "2. Direct Pressure: Press firmly and continuously over wound with clean gauze/cloth.\n"
            "3. Limb Tourniquet (arms/legs): If bleeding is life-threatening, apply 5-7.5 cm (2-3 in) ABOVE wound (between wound and heart) - NEVER over a joint.\n"
            "4. Twist windlass tightly until bleeding stops completely; lock rod and write exact application TIME.\n"
            "5. If bleeding persists, place a second tourniquet above the first. Treat for shock (keep warm, lay flat).\n"
            "DO NOT remove embedded objects or loosen/remove an applied tourniquet without medical authority.\n"
            "SOURCE: American Red Cross\r\n.\r\n"
        ),
    ),
    (
        "/ask thermal electrical chemical burn emergency first aid",
        "American Red Cross / ABA",
        (
            "BURN FIRST AID AT SEA (THERMAL / ELECTRICAL / CHEMICAL)\n"
            "1. Thermal Burns: Stop burning, remove clothing/jewelry NOT stuck to skin. Cool with clean cool running water 10-20 min (never >40 min; watch for hypothermia).\n"
            "2. Cover loosely with clean dry sterile dressing or plastic wrap.\n"
            "3. Electrical Burns: SHUT OFF POWER before touching casualty; monitor breathing and prepare for CPR.\n"
            "4. Chemical Burns: Wear PPE, brush off dry powder first, flush skin/eyes with clean water >=15 min.\n"
            "5. Seek urgent medevac/MRCC medical advice for face, hands, airway, electrical, chemical, or large burns.\n"
            "DO NOT apply ice, butter, oil, toothpaste, or break blisters.\n"
            "SOURCE: American Red Cross / ABA\r\n.\r\n"
        ),
    ),
    (
        "/ask emergency drinking water boiling bleach disinfection",
        "US EPA / WHO",
        (
            "EMERGENCY FRESHWATER DISINFECTION (EPA / WHO)\n"
            "1. Clarify First: Let cloudy freshwater settle, filter through clean cloth/coffee filter.\n"
            "2. Boiling (Safest): Bring to rolling boil >=1 full minute (3 min above 1,000 m altitude). Cool covered.\n"
            "3. Unscented Household Bleach (6% to 8.25% sodium hypochlorite):\n"
            "   - Clear water: 2 drops per 1 liter.\n"
            "   - Cloudy/cold water: 4 drops per 1 liter.\n"
            "   - Stir and wait 30 minutes. Must have faint chlorine smell; if not, repeat dose once and wait 15 min.\n"
            "DO NOT use scented, color-safe, or cleaner bleaches. Boiling/bleach CANNOT desalinate seawater.\n"
            "SOURCE: US EPA / WHO\r\n.\r\n"
        ),
    ),
    (
        "/ask dehydration oral rehydration solution ors recipe",
        "WHO / IFRC",
        (
            "DEHYDRATION & ORAL REHYDRATION SOLUTION (ORS)\n"
            "1. First Choice: Use standard WHO ORS packets mixed strictly with clean safe freshwater per label.\n"
            "2. Homemade Fallback (ONLY if no packets available):\n"
            "   - 1 liter clean safe freshwater.\n"
            "   - 1/2 level teaspoon salt (3.5 g).\n"
            "   - 6 to 8 level teaspoons sugar (30-40 g).\n"
            "   - Stir until fully dissolved. Solution should taste NO saltier than tears.\n"
            "3. Give small frequent sips; if vomiting occurs, wait 10 min then resume slower sips.\n"
            "DO NOT use seawater, exceed salt amount (causes hypernatremia), or give fluids to an unconscious person.\n"
            "SOURCE: WHO / IFRC\r\n.\r\n"
        ),
    ),
]


def seed_database() -> None:
    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)
        print(f"Cleared previous cache database: {DB_PATH}")

    now = time.time()
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE cache (
                selector TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                saved_at REAL NOT NULL,
                source_type TEXT NOT NULL DEFAULT 'live_cache',
                source_ref TEXT NOT NULL DEFAULT ''
            )
        """)
        cur.execute("CREATE VIRTUAL TABLE cache_fts USING fts5(selector, payload)")

        for selector, source_ref, payload in MARITIME_PACKS:
            cur.execute(
                """
                INSERT INTO cache (selector, payload, saved_at, source_type, source_ref)
                VALUES (?, ?, ?, 'verified_pack', ?)
                """,
                (selector, payload, now, source_ref),
            )
            cur.execute(
                "INSERT INTO cache_fts (selector, payload) VALUES (?, ?)",
                (selector, payload),
            )
            byte_len = len(payload.encode("utf-8"))
            print(f"  [+] Loaded ({byte_len:3d} B): {selector}")

        conn.commit()

    print(f"\nDone. Seeded {len(MARITIME_PACKS)} verified maritime offline packs into {DB_PATH}.")


if __name__ == "__main__":
    seed_database()