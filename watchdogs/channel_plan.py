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
    # only standard 20 MHz primaries count: some drivers (rt2800usb) also list
    # 40 MHz centre numbers (38, 46, ... 151, 159) and Japan's channel 14 - no
    # card is ever tuned to those, so they would only lower the coverage
    return sorted(((want | enabled) - (listed - enabled)) & want)


MAX_PIN_GROUP = 4                       # cards pinned to the SAME band at most


def band_pins(cards, modes):
    """Turn per-card band pins into the {phy: [channel numbers]} pins split_plan()
    wants. `cards` = tune_cards() output (in the order the player sees them),
    `modes` = {phy: "2.4" | "5"}. Cards pinned to the same band SHARE it in
    contiguous blocks: L = sorted channels of that band any card of the group can
    tune; L is cut into one contiguous run per card (runs of L, not of channel
    numbers) so that every card can tune all of its run. Choice: the smallest
    largest run; a tie goes to the earlier card order, then to the longer earlier
    run (2 x 1-13 -> 1-7 / 8-13). Returns (pins, issues); a group with no such
    split, an empty band or more than MAX_PIN_GROUP cards is left out with a reason."""
    import itertools
    by_phy = {c["phy"]: c for c in cards}
    pins, issues = {}, []
    for band, key in ((BAND_24, "band24"), (BAND_5, "band5")):
        group = [c["phy"] for c in cards if modes.get(c["phy"]) == band]
        if not group:
            continue
        if len(group) > MAX_PIN_GROUP:
            issues.append("%d cards pinned to %s GHz - at most %d" % (len(group), band, MAX_PIN_GROUP))
            continue
        cap = {p: {ch["number"] for ch in by_phy[p].get(key, [])} for p in group}
        empty = [p for p in group if not cap[p]]
        if empty:
            issues.append("%s: no %s GHz channel to pin" % (", ".join(empty), band))
            continue
        L = sorted(set().union(*cap.values()))
        k = len(group)
        if len(L) < k:
            issues.append("%s GHz has %d channel(s) for %d pinned cards" % (band, len(L), k))
            continue
        best = None                          # (max_run, perm_index, -lengths) -> assignment
        for pi, perm in enumerate(itertools.permutations(group)):
            for cuts in itertools.combinations(range(1, len(L)), k - 1):
                bounds = (0,) + cuts + (len(L),)
                runs = [L[bounds[i]:bounds[i + 1]] for i in range(k)]
                if not all(set(r) <= cap[p] for p, r in zip(perm, runs)):
                    continue
                score = (max(len(r) for r in runs), pi, tuple(-len(r) for r in runs))
                if best is None or score < best[0]:
                    best = (score, dict(zip(perm, runs)))
        if best is None:
            issues.append("%s GHz: no contiguous split for %s - unpin a card or change bands"
                          % (band, ", ".join(group)))
            continue
        pins.update(best[1])
    return pins, issues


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


# --------------------------------------------------------------------------- #
# M2: the channels a card may actually be TUNED to in this release: standard 20 MHz
# Wi-Fi channels, not disabled, integer MHz in the 2.4 / 5 GHz Wi-Fi ranges. DFS and
# no-IR channels ARE tunable: the monitor only listens (it never transmits) and the
# kernel allows a monitor on them. Without this every 5 GHz channel is out under the
# world regulatory domain "00" (all no-IR) and depends on which card set the country.
# --------------------------------------------------------------------------- #
def tunable(ch) -> bool:
    try:
        mhz = int(round(float(ch.get("freq_mhz", 0))))
    except (TypeError, ValueError):
        return False
    n = ch.get("number")
    if ch.get("disabled"):
        return False
    if ch.get("band") == 1:
        return n in STANDARD_24 and 2400 <= mhz <= 2500
    if ch.get("band") == 2:
        return n in STANDARD_5 and 5150 <= mhz <= 5895
    return False


def tune_cards(cards):
    """Copies of `cards` whose band24/band5 hold only tunable() channels."""
    out = []
    for c in cards:
        c2 = dict(c)
        c2["band24"] = [ch for ch in c.get("band24", []) if tunable(ch)]
        c2["band5"] = [ch for ch in c.get("band5", []) if tunable(ch)]
        out.append(c2)
    return out


def freqs_for(card, numbers) -> list:
    """Integer MHz, in plan order, of `numbers` on `card` (tunable channels only)."""
    by_num = {ch["number"]: int(round(float(ch["freq_mhz"])))
              for ch in card.get("band24", []) + card.get("band5", []) if tunable(ch)}
    return [by_num[n] for n in numbers if n in by_num]

