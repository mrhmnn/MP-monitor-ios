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
]
