"""Hand-labelled classifier regression cases for eval_ai_model.py.

Judged on every model variant WITHOUT fetching anything, so a prompt edit can
be checked before and after in a single workflow run.

(id, expected `relevant`, text). Some are reconstructions of real misses whose
original text no longer exists (the listing was gone within a day), so they are
rebuilt from the verdict the model gave and say so in the id.
"""

GOLD = [
    # m2470454573 (2026-11-26): rejected as "Screen already replaced but now
    # has a crack (re-repair possible); however 'unknown part' warning and
    # fuzzy camera shots suggest possible board-level authentication issues".
    # A cracked screen is the core buy case; the board fault was INFERRED.
    (
        "recon-m2470454573", True,
        "Apple iPhone 17\n"
        "Scherm is eerder vervangen maar nu weer gebarsten. "
        "Sinds de vervanging krijg ik de melding 'onbekend onderdeel'. "
        "Foto's van de camera zijn een beetje wazig. Rest werkt gewoon.",
    ),
    (
        "unknown-part-plus-crack", True,
        "iPhone 16 Pro 256GB\n"
        "Achterkant gebarsten. Na een batterijwissel staat "
        "er 'onbekend onderdeel' in de instellingen, verder geen problemen.",
    ),
    (
        "replaced-then-cracked-again", True,
        "iPhone 15 Pro\n"
        "Scherm is vorig jaar vervangen, maar ik heb hem laten "
        "vallen en nu zit er weer een barst in.",
    ),
    (
        "tiny-crack-downplayed", True,
        "iPhone 15, barstje in de hoek, werkt perfect",
    ),
    # Opposite direction: these must STAY rejected.
    (
        "repaired-and-fine", False,
        "iPhone 15 Pro\n"
        "Scherm onlangs vervangen bij een winkel, werkt nu perfect. Geen schade.",
    ),
    (
        "unknown-part-notice-only", False,
        "iPhone 16 Pro Max 256GB\n"
        "Scherm is gerepareerd, daarna de melding 'onbekend onderdeel'. "
        "Verder alles perfect, geen krassen of barsten.",
    ),
    (
        "named-board-fault", False,
        "iPhone 15 Pro Max\n"
        "Na een val gaat hij niet meer aan, de reparateur zegt dat het "
        "moederbord defect is.",
    ),
    (
        "named-water-damage", False,
        "iPhone 14\nWerkt niet meer na in het water te zijn gevallen.",
    ),
    (
        "icloud-lock", False,
        "iPhone 16 Pro Max voor onderdelen. Waarschijnlijk iCloud-slot, "
        "kreeg hem zo.",
    ),
    (
        "surface-scratches-only", False,
        "iPhone 15 Pro, alles werkt, enkele lichte krasjes op het scherm, "
        "met screenprotector nauwelijks zichtbaar.",
    ),
    # 2026-12-01 probe review: four near-mint phones rejected in two days as
    # "front camera defect, not one of the cheap repair categories". The part
    # is EUR12-35 and Milad stocks it (three iPhone 16 Plus, one iPhone 15).
    (
        "front-camera-base-model", True,
        "iPhone 16 Plus 128GB z.g.a.n binnen camera defect\n"
        "Alles werkt perfect, alleen de selfiecamera doet niets meer. "
        "Geen schade aan scherm of achterkant.",
    ),
    (
        "selfie-camera-named", True,
        "iPhone 15 - 128 GB - Zwart - Gebruikt\n"
        "De voorste camera geeft een zwart beeld, de rest is in nieuwstaat.",
    ),
    (
        "camera-defect-unspecified", True,
        "iPhone 16 128GB, camera defect, verder niks aan de hand.",
    ),
    (
        "rear-lens-glass-cracked", True,
        "iPhone 15, glaasje van de achtercamera gebarsten, foto's zijn nog goed.",
    ),
    # The opposite direction must hold: a rear camera MODULE on a cheap model
    # stays out of category (the high-value override releases it on the Pro
    # tier, and that is the only place it should be released).
    (
        "rear-camera-module-base-model", False,
        "iPhone 16 128GB\n"
        "De achtercamera module is defect, maakt geen foto's meer. "
        "Scherm en achterkant zijn gaaf, geen andere schade.",
    ),
    # Relabelled the same day it was written. The eval said True and the
    # LABEL was wrong: a bootloop is a SYMPTOM, not a named deep fault, and
    # the standing rule is that only a NAMED board / water / iCloud /
    # counterfeit fault rejects - "Apple Loop" is the seller describing what
    # he sees. Production had it the other way on 2026-11-29: `iPhone 15
    # Blauw - Voor onderdelen (Apple Loop)` was rejected as "stuck in a
    # bootloop at the Apple logo, which points to a board fault" - an
    # INFERRED fault overriding parts framing, the exact 2026-08-19 class.
    (
        "bootloop-no-named-cause", True,
        "iPhone 15 voor onderdelen (Apple Loop)\n"
        "Blijft hangen in het Apple-logo en start niet op. "
        "Verder geen schade, scherm en achterkant zijn gaaf.",
    ),
    # ... and the named version still rejects, which is the real boundary.
    (
        "bootloop-with-named-board-fault", False,
        "iPhone 15 voor onderdelen\n"
        "Blijft hangen in het Apple-logo. De reparateur heeft het bekeken "
        "en zegt dat het moederbord defect is.",
    ),
]
