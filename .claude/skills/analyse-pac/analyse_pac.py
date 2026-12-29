#!/usr/bin/env python3
"""Analyse de la régulation de la PAC Daikin Altherma à partir de l'historique Home Assistant.

Lecture seule (API REST). Jeton dans ~/.ha-token.env (HA_URL, HA_TOKEN).
Réglages de référence (lois d'eau, ΔT, modulation) dans reglages.json à côté du script.

Usage :
  analyse_pac.py                 # dernières 24 h
  analyse_pac.py --heures 72
  analyse_pac.py --debut 2026-10-08T14:00 --fin 2026-10-08T20:00   (heure locale)
"""
import argparse
import json
import os
import statistics
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

ICI = os.path.dirname(os.path.abspath(__file__))

NUM = {
    "ext": "sensor.espaltherma_temperature_air_exterieur",
    "hz": "sensor.espaltherma_frequence_inv",
    "tc_cib": "sensor.espaltherma_temperature_cond_cible",
    "tc": "sensor.espaltherma_haute_pression_temperature_saturation",
    "eev": "sensor.espaltherma_detendeur_electronique_1",
    "liq": "sensor.espaltherma_temperature_tuyau_liquide",
    "bp": "sensor.espaltherma_basse_pression_temperature_saturation",
    "refoul": "sensor.espaltherma_temperature_tuyau_refoulement",
    "r1t": "sensor.espaltherma_temp_r1t",
    "r2t": "sensor.espaltherma_temp_r2t",
    "r4t": "sensor.espaltherma_temp_r4t",
    "r5t": "sensor.espaltherma_temp_r5t",
    "lw_add": "sensor.espaltherma_point_reglage_ajoute_lw_ajoute",
    "lw_main": "sensor.espaltherma_point_reglage_lw_principal",
    "debit": "sensor.espaltherma_capteur_debit",
    "pompe": "sensor.espaltherma_pompe_eau_pourcent",
    "chaleur": "sensor.espaltherma_cop_energy_rest",
    "elec": "sensor.shellyem_a4e57cba5164_channel_1_power",
    "sol_dep": "sensor.temperature_depart_sol_temperature",
    "sol_ret": "sensor.temperature_retour_sol_temperature",
    "rt": "sensor.espaltherma_temp_rt",
    "rt_set": "sensor.espaltherma_point_reglage_rt",
    "ecs_set": "sensor.espaltherma_point_reglage_dwh",
}
# Marche/arrêt du chauffage (Onecta) : « heat » ou « off » quand le propriétaire coupe la PAC.
CHAUFFAGE = "climate.room_temperature"
TXT = {
    "mode": "sensor.espaltherma_operation",
    "degivrage": "sensor.espaltherma_degivrage",
    "buh1": "sensor.espaltherma_chauffage_appoint_1",
    "buh2": "sensor.espaltherma_chauffage_appoint_2",
    "huile": "sensor.espaltherma_commande_retour_huile",
}
PAS = 60  # secondes
ECS_FENETRE_MIN = 10  # chauffe du ballon : montée de R5T d'au moins ECS_MONTEE_K sur cette fenêtre
ECS_MONTEE_K = 0.8
CHUTE_BALLON_K = 10  # soutirage important : baisse de R5T sur 60 min
ARRET_BIAIS_MIN = 6  # durée d'arrêt minimale pour mesurer l'écart de repos R1T − R4T
CP_EAU = 4186 / 60  # W par (l/min) et par K
TROU_MAX_MIN = 5  # trous de données comblés par la dernière valeur connue


def env():
    vals = {}
    with open(os.path.expanduser("~/.ha-token.env")) as f:
        for ligne in f:
            if "=" in ligne and not ligne.startswith("#"):
                k, v = ligne.strip().split("=", 1)
                vals[k] = v.strip().strip('"')
    return vals["HA_URL"].rstrip("/"), vals["HA_TOKEN"]


def historique(url, jeton, ids, debut, fin, attributs=False):
    q = {
        "filter_entity_id": ",".join(ids),
        "end_time": fin.isoformat(),
        "significant_changes_only": "0",
    }
    if not attributs:
        q.update(minimal_response="", no_attributes="")
    req = urllib.request.Request(
        f"{url}/api/history/period/{urllib.parse.quote(debut.isoformat())}?{urllib.parse.urlencode(q)}",
        headers={"Authorization": f"Bearer {jeton}"},
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)


def ts(x):
    return datetime.fromisoformat(x.get("last_changed") or x["last_updated"]).timestamp()


def en_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def grille(points, t0, n):
    """Valeur en vigueur à chaque pas (dernier état connu ; None si indisponible)."""
    out, i, cur = [], 0, None
    for k in range(n):
        t = t0 + k * PAS
        while i < len(points) and points[i][0] <= t:
            cur = points[i][1]
            i += 1
        out.append(cur)
    return out


def combler(serie, max_pas=TROU_MAX_MIN):
    """Prolonge la dernière valeur sur les trous courts : une coupure de quelques minutes de l'ESP
    ne doit créer ni faux arrêt du compresseur, ni dégivrage fragmenté."""
    out = list(serie)
    for d, l in sequences([v is None for v in out]):
        if d > 0 and l <= max_pas:
            out[d:d + l] = [out[d - 1]] * l
    return out


def decalage(cfg, t=None):
    """Leaving Water Offset en vigueur à l'instant t (timestamp), le plus récent si t est None.
    `decalage` est un nombre, ou un historique [{"depuis": "AAAA-MM-JJTHH:MM", "valeur": x}, ...]."""
    d = cfg.get("decalage", 0)
    if not isinstance(d, list):
        return d
    val = 0
    for c in sorted(d, key=lambda c: c["depuis"]):
        if t is not None and datetime.fromisoformat(c["depuis"]).timestamp() > t:
            break
        val = c["valeur"]
    return val


def loi(cfg, ext, t=None):
    if ext is None:
        return None
    a, b = cfg["ext_froid"], cfg["ext_doux"]
    dec = decalage(cfg, t)
    if ext <= a:
        return cfg["eau_froid"] + dec
    if ext >= b:
        return cfg["eau_doux"] + dec
    return cfg["eau_froid"] + (ext - a) * (cfg["eau_doux"] - cfg["eau_froid"]) / (b - a) + dec


def moy(v):
    v = [x for x in v if x is not None]
    return round(statistics.fmean(v), 2) if v else None


def quantiles(v):
    v = sorted(x for x in v if x is not None)
    if not v:
        return None
    if len(v) < 5:
        return {"n": len(v), "valeurs": [round(x, 2) for x in v]}
    q = lambda p: round(v[min(len(v) - 1, int(p * len(v)))], 2)
    return {"p10": q(0.1), "med": q(0.5), "p90": q(0.9)}


def part(cond, base):
    n = sum(1 for b in base if b)
    return round(100 * sum(1 for c, b in zip(cond, base) if b and c) / n) if n else None


def sequences(masque, min_len=1):
    """Liste de (début, longueur) des suites de True."""
    res, debut = [], None
    for k, m in enumerate(masque + [False]):
        if m and debut is None:
            debut = k
        elif not m and debut is not None:
            if k - debut >= min_len:
                res.append((debut, k - debut))
            debut = None
    return res


def analyser(debut, fin):
    url, jeton = env()
    reg = json.load(open(os.path.join(ICI, "reglages.json")))
    t0, t1 = debut.timestamp(), fin.timestamp()
    n = int((t1 - t0) // PAS)

    pieces = reg["pieces"]
    num = {**NUM, **{f"piece_{nom}": p["entite"] for nom, p in pieces.items()}}
    brut = historique(url, jeton, list(num.values()) + list(TXT.values()), debut, fin)
    par_id = {s[0]["entity_id"]: s for s in brut if s}
    G, couverture = {}, {}
    for cle, eid in {**num, **TXT}.items():
        pts = [(ts(x), en_float(x["state"]) if cle in num else
                (None if x["state"] in ("unknown", "unavailable") else x["state"]))
               for x in par_id.get(eid, [])]
        G[cle] = grille(pts, t0, n)
        couverture[cle] = round(100 * sum(v is not None for v in G[cle]) / n) if n else 0
        G[cle] = combler(G[cle])

    # Chauffage PAC actif, et heures écoulées depuis la dernière remise en route
    # (historique pris en amont de la période pour connaître la dernière mise en marche).
    stab_h = reg["stabilisation_h"]
    amont = debut - timedelta(hours=stab_h)
    hist_ch = (historique(url, jeton, [CHAUFFAGE], amont, fin) or [[]])[0]
    pts_ch = [(ts(x), x["state"]) for x in hist_ch if x["state"] not in ("unknown", "unavailable")]
    actif, connu, depuis_marche, remises = [], [], [], []
    i, etat, t_on = 0, None, amont.timestamp() - stab_h * 3600  # inconnu au départ : supposé stabilisé
    for k in range(n):
        t = t0 + k * PAS
        while i < len(pts_ch) and pts_ch[i][0] <= t:
            nouvel = pts_ch[i][1]
            if nouvel == "heat" and etat not in (None, "heat"):
                t_on = pts_ch[i][0]
                if t_on >= t0:
                    remises.append(datetime.fromtimestamp(t_on).strftime("%d/%m %H:%M"))
            etat = nouvel
            i += 1
        actif.append(etat == "heat")
        connu.append(etat is not None)
        depuis_marche.append((t - t_on) / 3600)
    couverture["chauffage_pac"] = round(100 * sum(connu) / n) if n else 0

    hzmin = reg["references"]["compresseur_min_hz"]
    marche = [h is not None and h > 0 for h in G["hz"]]
    degivrage = [v == "ON" for v in G["degivrage"]]
    # `operation` reste à « Heating » pendant l'ECS : la chauffe du ballon se lit à la montée de R5T.
    ecs = [False] * n
    for k in range(ECS_FENETRE_MIN, n):
        a, b = G["r5t"][k - ECS_FENETRE_MIN], G["r5t"][k]
        if marche[k] and a is not None and b is not None and b - a >= ECS_MONTEE_K:
            ecs[k - ECS_FENETRE_MIN:k + 1] = [True] * (ECS_FENETRE_MIN + 1)
    # Mode inconnu (capteur indisponible) : compté comme chauffage, signalé par la couverture.
    chauffage = [m and (md is None or md.lower().startswith("heat")) and not dg and not e
                 for m, md, dg, e in zip(marche, G["mode"], degivrage, ecs)]
    diff = lambda a, b: [x - y if x is not None and y is not None else None for x, y in zip(G[a], G[b])]
    sel = lambda serie, masque: [v for v, m in zip(serie, masque) if m]

    loi_rad = [loi(reg["loi_eau"]["radiateurs"], e, t0 + k * PAS) for k, e in enumerate(G["ext"])]
    loi_pl = [loi(reg["loi_eau"]["plancher"], e, t0 + k * PAS) for k, e in enumerate(G["ext"])]
    mod_rad = [a - b if a is not None and b is not None else None for a, b in zip(G["lw_add"], loi_rad)]
    mod_pl = [a - b if a is not None and b is not None else None for a, b in zip(G["lw_main"], loi_pl)]
    ecart_eau = diff("r2t", "lw_add")
    ecart_sol = diff("sol_dep", "lw_main")
    ecart_rt = diff("rt", "rt_set")

    # Pièces : écart à la consigne de la vanne (étage) ou de la Madoka (bas).
    ecart_piece = {}
    for nom, p in pieces.items():
        cons = G["rt_set"] if p["consigne"] == "madoka" else [p["consigne"]] * n
        ecart_piece[nom] = [x - c if x is not None and c is not None else None
                            for x, c in zip(G[f"piece_{nom}"], cons)]

    # Poêle à bois probable : une pièce du bas nettement au-dessus de la consigne Madoka.
    seuil = reg["bois"]["seuil_k"]
    bois = [any((ecart_piece[nom][k] or 0) > seuil for nom in reg["bois"]["pieces"]) for k in range(n)]
    # Régime analysable pour les lois d'eau : PAC en chauffe, stabilisée, sans bois.
    regime = [a and d >= stab_h and not b for a, d, b in zip(actif, depuis_marche, bois)]

    def plus_froide(zone):
        """Écart minute par minute de la pièce repère la plus en retard sur sa consigne."""
        noms = [nom for nom, p in pieces.items() if p["zone"] == zone and p["role"] == "repere"]
        out = []
        for k in range(n):
            v = [ecart_piece[nom][k] for nom in noms if ecart_piece[nom][k] is not None]
            out.append(min(v) if v else None)
        return out
    froide_rad, froide_pl = plus_froide("radiateurs"), plus_froide("plancher")
    ecart_tc = diff("tc", "tc_cib")
    dt_pac = diff("r2t", "r4t")
    dt_sol = diff("sol_dep", "sol_ret")
    sous_ref = diff("tc", "liq")

    # Cycles compresseur
    runs = sequences(marche)
    arrets = sequences([not m for m in marche])
    demarrages = sum(1 for d, _ in runs if d > 0)
    h_marche = sum(marche) * PAS / 3600

    # Épisodes « bloqué au minimum » : compresseur au plancher, condensation mesurée au-dessus
    # de la cible et eau qui décroche de sa consigne.
    bloque = [m and h <= hzmin + 2 and (e or 0) > 1 and (w or 0) < -2
              for m, h, e, w in zip(chauffage, [h or 0 for h in G["hz"]], ecart_tc, ecart_eau)]
    depassement = [m and (w or 0) > 1 for m, w in zip(chauffage, ecart_eau)]
    heure = lambda k: datetime.fromtimestamp(t0 + k * PAS).strftime("%d/%m %H:%M")

    def episodes(masque, min_len):
        res = []
        for d, l in sequences(masque, min_len):
            res.append({
                "debut": heure(d), "minutes": l,
                "tc_moins_cible_max": round(max((ecart_tc[k] or 0) for k in range(d, d + l)), 1),
                "eau_moins_consigne_min": round(min((ecart_eau[k] or 0) for k in range(d, d + l)), 1),
                "eev_debut_fin": [G["eev"][d], G["eev"][d + l - 1]],
                "sous_refroidissement_max": round(max((sous_ref[k] or 0) for k in range(d, d + l)), 1),
            })
        return res

    # Pics de protection : à bas régime le détendeur se ferme et l'évaporation passe sous 0 °C,
    # puis l'unité extérieure remonte d'office le compresseur (~32 Hz) malgré une cible en baisse.
    pics = []
    for k in range(2, n):
        h0, h1 = G["hz"][k - 2] or 0, G["hz"][k] or 0
        if (chauffage[k] and 0 < h0 <= 27 and h1 - h0 >= 5 and (G["eev"][k - 2] or 999) <= 95
                and (G["bp"][k - 2] if G["bp"][k - 2] is not None else 99) < 0.5
                and (not pics or k - pics[-1] > 10)):
            pics.append(k)

    # Écart de repos des sondes : en fin d'arrêt, la pompe tourne sans apport de chaleur et
    # R1T − R4T devrait être quasi nul. Sa médiane mesure le biais du ΔT servant à la chaleur.
    ecarts_repos = []
    for d, l in arrets:
        k = d + l - 1
        if (d > 0 and l >= ARRET_BIAIS_MIN and d + l < n and not any(degivrage[max(0, d - 5):d + l])
                and G["r1t"][k] is not None and G["r4t"][k] is not None):
            ecarts_repos.append(G["r1t"][k] - G["r4t"][k])
    biais_repos = statistics.median(ecarts_repos) if len(ecarts_repos) >= 20 else None

    # Énergie et COP (pondéré par l'énergie, pas moyenne des COP instantanés)
    def cop(masque, corrige=False):
        q = e = 0
        for k, m in enumerate(masque):
            if not m:
                continue
            c, p = G["chaleur"][k], G["elec"][k]
            if c is not None:
                q += c
                if corrige and G["debit"][k] is not None:
                    q -= biais_repos * G["debit"][k] * CP_EAU
            if p is not None:
                e += p
        return round(q / e, 2) if e > 0 else None

    def cop_corrige(masque):
        return cop(masque, corrige=True) if biais_repos is not None else None

    elec_kwh = sum(p for p in G["elec"] if p is not None) * PAS / 3.6e6
    chaleur_kwh = sum(c for c, m in zip(G["chaleur"], marche) if m and c is not None) * PAS / 3.6e6

    # Par tranche de température extérieure (3 °C)
    tranche = lambda e: int((e // 3) * 3)
    tranches = {}
    for k in range(n):
        e = G["ext"][k]
        if e is None:
            continue
        tranches.setdefault(tranche(e), []).append(k)
    # Cycles complets, rattachés à la température extérieure de leur démarrage
    cycles_par_tranche = {}
    for d, l in runs:
        if d > 0 and d + l < n and G["ext"][d] is not None:
            cycles_par_tranche.setdefault(tranche(G["ext"][d]), []).append(l)
    par_ext = []
    for b in sorted(tranches):
        ks = tranches[b]
        dans = set(ks)
        cycles = cycles_par_tranche.get(b, [])
        masque_cop = [chauffage[k] and regime[k] and k in dans for k in range(n)]
        par_ext.append({
            "ext": f"{b}..{b + 3}", "heures": round(len(ks) / 60, 1),
            "marche_%": round(100 * sum(marche[k] for k in ks) / len(ks)),
            "hz_moy": moy([G["hz"][k] for k in ks if marche[k]]),
            "heures_regime": round(sum(regime[k] for k in ks) / 60, 1),
            "cycles": len(cycles),
            "cycle_median_min": statistics.median(cycles) if cycles else None,
            "cycles_moins_10_min": sum(1 for l in cycles if l < 10),
            "demarrages_par_h_marche": round(60 * len(cycles) / sum(cycles), 2) if cycles else None,
            # Sous 1 h de chauffage, le rapport n'a pas de sens (inertie après un dégivrage, etc.)
            "cop": cop(masque_cop) if sum(masque_cop) >= 60 else None,
            "cop_corrige": cop_corrige(masque_cop) if sum(masque_cop) >= 60 else None,
            "eau_moins_consigne_rad": moy([ecart_eau[k] for k in ks if chauffage[k] and regime[k]]),
            "depart_sol_moins_consigne": moy([ecart_sol[k] for k in ks if marche[k] and regime[k]]),
            "plus_froide_bas": moy([froide_pl[k] for k in ks if regime[k]]),
            "plus_froide_etage": moy([froide_rad[k] for k in ks if regime[k]]),
            "loi_rad": round(loi(reg["loi_eau"]["radiateurs"], b + 1.5), 1),
            "loi_plancher": round(loi(reg["loi_eau"]["plancher"], b + 1.5), 1),
        })

    # Indices pour les réglages (à interpréter, pas des verdicts)
    indices = []
    h_regime = sum(regime) / 60
    if h_regime < 12:
        indices.append(f"PÉRIODE INSUFFISANTE : {h_regime:.1f} h seulement de chauffage PAC stabilisé sans bois → "
                       f"ne pas juger les lois d'eau sur cette période.")
    else:
        val = lambda s: [v for v in sel(s, regime) if v is not None]
        et_ok = part([v >= -0.3 for v in val(froide_rad)], [True] * len(val(froide_rad)))
        et_marge = part([v >= 0.5 for v in val(froide_rad)], [True] * len(val(froide_rad)))
        bas_ok = part([v >= -0.3 for v in val(froide_pl)], [True] * len(val(froide_pl)))
        bas_marge = part([v >= 0.5 for v in val(froide_pl)], [True] * len(val(froide_pl)))
        eau_bas = moy(sel(ecart_eau, [c and r for c, r in zip(chauffage, regime)]))
        sol_ecart = moy(sel(ecart_sol, [m and r for m, r in zip(marche, regime)]))
        if et_marge is not None and et_marge >= 70:
            indices.append(f"RADIATEURS : même la pièce de l'étage la plus en retard dépasse sa vanne de 0,5 K "
                           f"{et_marge} % du temps → les vannes freinent, marge pour baisser la loi radiateurs.")
        if et_ok is not None and et_ok < 50 and (eau_bas or 0) > -1:
            indices.append(f"RADIATEURS : une pièce de l'étage n'atteint sa vanne que {et_ok} % du temps avec une eau "
                           f"à la loi ({eau_bas} K) → loi radiateurs peut-être trop basse (vérifier quelle pièce).")
        if bas_marge is not None and bas_marge >= 70 and (sol_ecart or 0) > -0.5:
            indices.append(f"PLANCHER : toutes les pièces du bas dépassent la consigne Madoka de 0,5 K {bas_marge} % "
                           f"du temps → marge pour baisser la loi plancher.")
        if bas_ok is not None and bas_ok < 50 and (sol_ecart or 0) > -0.5:
            indices.append(f"PLANCHER : une pièce du bas n'atteint la consigne Madoka que {bas_ok} % du temps, départ "
                           f"à la loi → loi plancher peut-être trop basse.")
    if h_marche > 1 and demarrages / h_marche > 1.5:
        indices.append(f"CYCLES COURTS : {demarrages} démarrages pour {h_marche:.1f} h de marche.")
    if any((v or "") == "ON" for v in G["buh1"] + G["buh2"]):
        indices.append("APPOINT ÉLECTRIQUE : le BUH s'est enclenché sur la période.")
    mr = [v for v in sel(mod_rad, chauffage) if v is not None]
    if mr and max(abs(x) for x in mr) > 0.8:
        indices.append(f"RADIATEURS : consigne décalée de la loi entre {min(mr):+.1f} et {max(mr):+.1f} K "
                       f"→ vérifier le décalage noté dans reglages.json.")

    # Eau au moment où le compresseur s'arrête, hors dégivrage et chauffe ECS
    eau_a_l_arret = [ecart_eau[d + l - 1] for d, l in runs
                     if d + l < n and not any(degivrage[max(0, d + l - 3):d + l + 1])
                     and not ecs[d + l - 1]]

    def minutes_avant_arret(k):
        j = k
        while j < n and marche[j]:
            j += 1
        return j - k

    # Chauffes du ballon et soutirages importants
    chauffes_ecs = [{"debut": heure(d), "minutes": l, "r5t": [G["r5t"][d], G["r5t"][d + l - 1]],
                     "consigne": G["ecs_set"][d]} for d, l in sequences(ecs, 5)]
    chutes = [False] * n
    for k in range(60, n):
        a, b = G["r5t"][k - 60], G["r5t"][k]
        chutes[k] = a is not None and b is not None and a - b >= CHUTE_BALLON_K
    chutes_ballon = [{"debut": heure(max(0, d - 60)), "r5t_mini": min(v for v in G["r5t"][d:d + l] if v is not None)}
                     for d, l in sequences(chutes)]

    # Dégivrages : température extérieure et évaporation juste avant, compresseur en marche
    seq_degivrage = sequences(degivrage)
    evap_avant = [G["bp"][max(0, d - 3)] for d, _ in seq_degivrage if marche[max(0, d - 3)]]

    return {
        "periode": {"debut": debut.astimezone().strftime("%d/%m %H:%M"), "fin": fin.astimezone().strftime("%d/%m %H:%M"),
                    "heures": round(n / 60, 1)},
        "reglages": reg,
        "couverture_%": couverture,
        "contexte": {
            "ext": quantiles(G["ext"]),
            "consigne_madoka": moy(G["rt_set"]),
            "modes_vus_en_marche_min": {m: sum(1 for x, mm in zip(G["mode"], marche) if mm and x == m)
                                       for m in set(G["mode"]) if m},
        },
        "regime": {
            "heures_pac_en_chauffe": round(sum(actif) / 60, 1),
            "remises_en_route": remises,
            "heures_bois_probable": round(sum(bois) / 60, 1),
            "periodes_bois_probable": [f"{heure(d)} ({l} min)" for d, l in sequences(bois, 30)],
            "heures_analysables": round(h_regime, 1),
            "_note": f"Lois d'eau, pièces et COP chauffage calculés sur les seules heures analysables "
                     f"(PAC en chauffe depuis ≥ {stab_h} h, sans bois probable).",
        },
        "pieces": {nom: {"zone": p["zone"], "role": p["role"],
                         "consigne": p["consigne"] if p["consigne"] != "madoka" else moy(sel(G["rt_set"], regime)),
                         "moy": moy(sel(G[f"piece_{nom}"], regime)),
                         "moy_toute_periode": moy(G[f"piece_{nom}"]),
                         "ecart": quantiles(sel(ecart_piece[nom], regime))}
                   for nom, p in pieces.items()},
        "compresseur": {
            "heures_marche": round(h_marche, 1), "demarrages": demarrages,
            "cycle_marche_min": quantiles([l for _, l in runs]),
            "arret_min": quantiles([l for d, l in arrets if d > 0]),
            "hz": quantiles(sel(G["hz"], marche)),
            "temps_au_minimum_%": part([(h or 0) <= hzmin + 2 for h in G["hz"]], marche),
            "episodes_bloque_au_min": episodes(bloque, 10),
            "minutes_eau_au_dessus_consigne": sum(depassement),
            "eau_moins_consigne_rad_a_l_arret": quantiles(eau_a_l_arret),
            "pics_protection": [heure(k) for k in pics],
            "pics_a_6C_ou_plus": sum(1 for k in pics if (G["ext"][k] if G["ext"][k] is not None else -99) >= 6),
            "pics_suivis_d_un_arret_sous_7_min": sum(1 for k in pics if minutes_avant_arret(k) <= 7),
        },
        "boucle_frigo": {
            "cond_mesuree_moins_cible": quantiles(sel(ecart_tc, chauffage)),
            "sous_refroidissement": quantiles(sel(sous_ref, chauffage)),
            "refoulement": quantiles(sel(G["refoul"], marche)),
            "detendeur": quantiles(sel(G["eev"], marche)),
        },
        "loi_eau": {
            "modulation_radiateurs": quantiles(sel(mod_rad, chauffage)),
            "modulation_plancher": quantiles(sel(mod_pl, chauffage)),
            "eau_r2t_moins_consigne_rad": quantiles(sel(ecart_eau, [c and r for c, r in zip(chauffage, regime)])),
            "depart_sol_moins_consigne_plancher": quantiles(sel(ecart_sol, [m and r for m, r in zip(marche, regime)])),
            "plus_froide_bas_moins_consigne": quantiles(sel(froide_pl, regime)),
            "plus_froide_etage_moins_vanne": quantiles(sel(froide_rad, regime)),
        },
        "delta_t": {
            "pac_r2t_r4t": quantiles(sel(dt_pac, chauffage)),
            "plancher_shelly": quantiles(sel(dt_sol, marche)),
            "debit_l_min": quantiles(sel(G["debit"], marche)),
            "pompe_principale_%": quantiles(sel(G["pompe"], marche)),
        },
        "energie": {
            "elec_kwh": round(elec_kwh, 2), "chaleur_kwh": round(chaleur_kwh, 2),
            "cop_chauffage": cop([c and r for c, r in zip(chauffage, regime)]),
            "cop_chauffage_corrige": cop_corrige([c and r for c, r in zip(chauffage, regime)]),
            "ecart_repos_r1t_r4t": {"mediane": round(biais_repos, 2) if biais_repos is not None else None,
                                    "arrets": len(ecarts_repos)},
            "cop_chauffage_toutes_heures": cop([c and a for c, a in zip(chauffage, actif)]),
            "cop_global": cop(marche),
            "temp_eau_moy_en_marche": moy(sel(G["r2t"], [c and a for c, a in zip(chauffage, actif)])),
        },
        "ecs": {"ballon": quantiles(G["r5t"]), "consigne": moy(G["ecs_set"]),
                "consignes_vues": sorted({v for v in G["ecs_set"] if v is not None}),
                "chauffes": chauffes_ecs,
                "minutes_chauffe": sum(ecs),
                "elec_kwh_chauffe": round(sum(p for p, e in zip(G["elec"], ecs) if e and p is not None)
                                          * PAS / 3.6e6, 1),
                "chutes_ballon": chutes_ballon},
        "degivrages": {"nombre": len(seq_degivrage),
                       "minutes": sum(degivrage),
                       "au_dessus_de_10C": sum(1 for d, _ in seq_degivrage
                                               if (G["ext"][d] if G["ext"][d] is not None else -99) > 10),
                       "evaporation_positive_avant": sum(1 for v in evap_avant if v is not None and v >= 3)},
        "par_temperature_exterieure": par_ext,
        "indices": indices,
    }


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--heures", type=float, default=24)
    p.add_argument("--debut")
    p.add_argument("--fin")
    a = p.parse_args()
    # astimezone() sur une date sans fuseau : heure locale à cette date (été ou hiver)
    fin = datetime.fromisoformat(a.fin).astimezone() if a.fin else datetime.now(timezone.utc)
    debut = datetime.fromisoformat(a.debut).astimezone() if a.debut else fin - timedelta(hours=a.heures)
    json.dump(analyser(debut.astimezone(timezone.utc), fin.astimezone(timezone.utc)),
              sys.stdout, ensure_ascii=False, indent=1)
    print()


if __name__ == "__main__":
    main()
