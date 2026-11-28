"""Channel plans for the multi-card passive Wi-Fi monitor (M1, read-only logic).

Pure computation, no side effects and no radio access: given the card inventory
from radio_detect.monitor_cards(), it works out which channels each card should
hop, how long a full cycle takes, and how much of the chosen band is covered.
Used by SYSTEM > Radio to preview a plan before any listening starts.

Two policies:
  - auto split: spread a band's usable channels across the cards with no overlap,
    most constrained channels first, keeping the slowest card's cycle short,
  - manual pins: force specific channels onto a specific card.
"""

DEFAULT_DWELL_MS = 250
DWELL_MIN_MS = 100
DWELL_MAX_MS = 2000

BAND_24 = "2.4"
BAND_5 = "5"
BAND_BOTH = "both"
BANDS = (BAND_24, BAND_5, BAND_BOTH)

# Channels a band is expected to have (20 MHz primaries). Coverage is measured
# against these plus anything a card reports, minus what the regulatory domain
# disables on every card that lists it - so "both" with a 2.4-only card shows the
# missing 5 GHz instead of a false 100 %.
STANDARD_24 = tuple(range(1, 14))
STANDARD_5 = (36, 40, 44, 48, 52, 56, 60, 64,
              100, 104, 108, 112, 116, 120, 124, 128, 132, 136, 140, 144,
              149, 153, 157, 161, 165)


def _card_usable(card, band):
    """Usable channel dicts a card offers for the chosen band(s)."""
    chans = []
    if band in (BAND_24, BAND_BOTH):
        chans += card.get("band24", [])
    if band in (BAND_5, BAND_BOTH):
        chans += card.get("band5", [])
    return chans


def ranges(nums) -> str:
    """Compact channel list: 1-13,36-64,100-144 (steps of 1 on 2.4, 4 on 5 GHz)."""
    nums = sorted(set(nums))
    out, i = [], 0
    while i < len(nums):
        j = i
        step = 1 if nums[i] <= 14 else 4
        while j + 1 < len(nums) and nums[j + 1] - nums[j] == step:
            j += 1
        out.append(str(nums[i]) if j == i else "%d-%d" % (nums[i], nums[j]))
        i = j + 1
    return ",".join(out)


def clamp_dwell(ms) -> int:
    try:
        ms = int(ms)
    except (TypeError, ValueError):
        ms = DEFAULT_DWELL_MS
    return max(DWELL_MIN_MS, min(DWELL_MAX_MS, ms))


def _requested(cards, band):
    """Channel numbers the chosen band(s) should cover (see STANDARD_*)."""
    want = set()
    bands = {BAND_24: (1,), BAND_5: (2,), BAND_BOTH: (1, 2)}[band]
    if 1 in bands:
        want |= set(STANDARD_24)
    if 2 in bands:
        want |= set(STANDARD_5)
    # what the cards REPORT (all of them, also an excluded one: its view of the
    # regulatory domain is just as valid) - a channel is dropped only when every
    # card that lists it has it disabled
    listed, enabled = set(), set()
    for c in cards:
        for ch in c.get("channels", []):
            if ch.get("band") in bands:
                listed.add(ch["number"])
                if not ch.get("disabled"):
                    enabled.add(ch["number"])
        enabled |= {ch["number"] for ch in _card_usable(c, band)}   # cards without a full list
    return sorted((want | enabled) - (listed - enabled))


def split_plan(cards, band=BAND_BOTH, dwell_ms=DEFAULT_DWELL_MS, pins=None):
    """Compute a monitor plan. Returns:
      {band, dwell_ms, per_card:{phy:{channels:[n], cycle_ms}}, covered:[n],
       requested:[n], total_usable:[n], coverage_pct, max_cycle_ms,
       unassignable:[n], pin_issues:[str]}.
    `unassignable` = requested channels no available card can take. `pins` =
    {phy: [channel numbers]}: a pinned card hops EXACTLY its valid pins and gets
    nothing from the auto split; a pin the card cannot tune, or one already pinned
    elsewhere, is left out and reported in pin_issues. Nothing here touches a radio.
    """
    if band not in BANDS:
        band = BAND_BOTH
    dwell_ms = clamp_dwell(dwell_ms)
    pins = pins or {}

    pool = {}                                   # channel number -> channel dict
    cap = {}                                    # phy -> {channel numbers it can tune}
    for c in cards:
        nums = set()
        for ch in _card_usable(c, band):
            pool.setdefault(ch["number"], ch)
            nums.add(ch["number"])
        cap[c["phy"]] = nums

    plan = {c["phy"]: [] for c in cards}
    assigned = set()
    pinned = set()
    issues = []

    # 1) manual pins first: a pinned card hops exactly its valid pins
    for phy, chs in pins.items():
        if phy not in plan:
            issues.append("%s: no such card" % phy)
            continue
        pinned.add(phy)
        for n in chs:
            if n not in cap[phy]:
                issues.append("%s: cannot tune channel %s" % (phy, n))
            elif n in assigned:
                issues.append("%s: channel %s is already pinned to another card" % (phy, n))
            else:
                plan[phy].append(n)
                assigned.add(n)

    # 2) spread the rest. The most constrained channels go first (those only few
    #    cards can tune), each to the able card with the fewest channels so far;
    #    ties go to the card that can tune less, so a versatile card is not
    #    loaded with channels a narrower card could have taken. This keeps the
    #    slowest card's cycle - the plan's full cycle - as short as possible.
    unassignable = []
    able_of = {n: [c["phy"] for c in cards if n in cap[c["phy"]] and c["phy"] not in pinned]
               for n in pool}
    for n in sorted(pool, key=lambda n: (len(able_of[n]), n)):
        if n in assigned:
            continue
        able = able_of[n]
        if not able:
            unassignable.append(n)
            continue
        tgt = min(able, key=lambda p: (len(plan[p]), len(cap[p]), p))
        plan[tgt].append(n)
        assigned.add(n)
    unassignable.sort()

    per_card = {phy: {"channels": sorted(chs), "cycle_ms": len(chs) * dwell_ms}
                for phy, chs in plan.items()}
    req = _requested(cards, band) if cards else []
    got = assigned & set(req)
    return {
        "band": band,
        "dwell_ms": dwell_ms,
        "per_card": per_card,
        "covered": sorted(assigned),
        "requested": req,
        "total_usable": sorted(pool),
        "coverage_pct": round(100.0 * len(got) / len(req)) if req else 0,
        "max_cycle_ms": max((v["cycle_ms"] for v in per_card.values()), default=0),
        "unassignable": sorted(set(req) - assigned),
        "pin_issues": issues,
    }
