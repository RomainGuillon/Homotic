# Copyright (c) 2026 Romain Guillon
#
# Distribué sous licence MIT. Vous pouvez utiliser, modifier et
# redistribuer ce fichier, y compris commercialement, à condition de
# conserver la présente mention de copyright.
# Voir le fichier LICENSE à la racine du dépôt.

"""Calcul de la meilleure heure de démarrage du chauffe-eau.

Durée et énergie de la chauffe : celles qu'annonce le besoin
``estimation_chauffe`` quand il est branché et qu'il répond — une estimation
faite d'après la température du ballon et ses chauffes passées. Sinon, les
réglages : temp_chauffe_ete (1 h par défaut) ou temp_chauffe_hiver (1 h 30)
selon les switchs Été/Hiver, et conso_chauffe_eau. Les fenêtres testées
couvrent la durée arrondie au pas de prévision de 30 min supérieur.

Sur chaque fenêtre possible de la journée à venir :

    production = somme des prévisions sur la fenêtre (kWh)
    surplus    = production − talon de la maison sur la durée
    import     = besoin du ballon − surplus, borné à 0

Autrement dit : si la production couvre le ballon ET le talon de la maison,
rien n'est acheté (0 €) ; sinon l'écart est acheté au réseau.

On retient la fenêtre dont l'import est le plus faible, et la plus tôt à
import égal.

    COÛT JOUR = import × prix du kWh en heures pleines (couleur du jour)
    COÛT NUIT = besoin du ballon × prix du kWh en heures creuses (celles de
                la veille pour une chauffe avant 6h calculée avant 6h)

Le solaire autoconsommé ne coûte rien : aucun manque à gagner de revente
n'entre dans le calcul. Si « optimiser » est coché, la nuit ne l'emporte que
si elle fait gagner au moins ``ecart_nuit_cts`` (10 centimes par défaut) :
en dessous, la chauffe reste en journée, où une éclaircie de plus que prévu
peut encore effacer l'écart. Sans « optimiser », on garde simplement la
fenêtre retenue ci-dessus.

Les données d'entrée — la prévision de production, la tarification,
l'estimation de la chauffe — viennent de **besoins déclarés** (voir ``conf.py`` et
``docs/09-liaisons-entre-modules.md``) : ce module ne connaît aucun autre
module par son nom. Sans prévision branchée, le calcul se rabat sur l'heure
de nuit ; sans tarifs, il garde le créneau solaire sans arbitrer les coûts.

Le calcul n'est JAMAIS automatique : il n'a lieu que sur demande (action de
scénario « recalculer », ou bouton Recalculer de l'onglet). Son résultat est
mémorisé (réglage ``dernier_calcul``) et c'est cette photo que lisent le
tableau de bord, les infos du module et les déclencheurs de scénario. Sinon
l'heure retenue se déplacerait toute seule au fil de la journée : le calcul
ne considère que les créneaux à venir, donc à 12h30 le créneau de 12h30 n'est
déjà plus candidat et l'heure recule devant l'horloge.

Le dernier calcul de nuit chiffré est aussi gardé à part (réglage
``comparaison_nuit``) : les recalculs de la journée ne comparent pas, mais
l'onglet continue de montrer ce que la comparaison de la nuit avait donné.
"""

import json
import math
from datetime import date, datetime, timedelta

from core.services import get_setting, get_variable, journal, set_setting

MODULE = "heure_demarrage"
CLE_DERNIER = "dernier_calcul"
CLE_COMPARAISON_NUIT = "comparaison_nuit"
VARIABLE_HEURE = "heure_demarrage_chauffe_eau"

from . import api


def _forecast_points():
    """Prévision de production du jour, restreinte à ce qui reste à venir.

    La courbe vient du besoin ``prevision_pv`` : ce module ne sait pas qu'un
    module « solcast » existe, il sait qu'il lui faut une prévision en kW.
    Le filtre « à venir » reste ici, c'est sa règle à lui — on ne peut pas
    programmer une chauffe dans le passé.
    """
    from core.liaisons import lire_besoin

    points, err = lire_besoin(MODULE, "prevision_pv")
    if err:
        return [], err
    if not points:
        return [], "prévisions indisponibles"

    now = datetime.now().astimezone()
    today = date.today()
    return [(t, kw) for t, kw in points if t.date() == today and t >= now], ""


def _duree_et_besoin():
    """Durée (min) et énergie (kWh) de la chauffe à placer, et d'où elles viennent.

    Retourne ``(duree_min, besoin_kwh, estimation)``. Si le besoin
    ``estimation_chauffe`` est branché et annonce une durée et une énergie
    utilisables, ce sont elles : la chauffe du jour, estimée d'après l'état
    du ballon. Dans tous les autres cas — besoin non branché, fournisseur en
    panne, ou qui préfère se taire — on retombe sur les réglages du module :
    durée de la saison et consommation saisie. C'est le comportement
    d'avant, il ne peut donc pas être pire.

    ``estimation`` est mémorisée avec le calcul, pour que l'écran et le
    Journal disent sur quoi la durée repose : ``None`` si rien n'est
    branché, sinon ``{"disponible", "temperature", "temperature_depart",
    "ecart_depart", "chauffes", "bornee", "raison"}`` — ``raison``
    expliquant un repli.
    """
    from core.liaisons import lire_besoin

    reglages = (api.duree_chauffe_min(), api.conso_chauffe_eau())
    annonce, _err = lire_besoin(MODULE, "estimation_chauffe")
    if not isinstance(annonce, dict):
        return (*reglages, None)

    try:
        duree = int(round(float(annonce.get("duree_min"))))
        besoin = float(annonce.get("besoin_kwh"))
    except (TypeError, ValueError):
        duree, besoin = 0, 0.0
    estimation = {
        "disponible": duree > 0 and besoin > 0,
        "temperature": annonce.get("temperature"),
        # Température attendue au départ, quand le fournisseur corrige la
        # température lue de l'écart habituel entre le calcul et la chauffe.
        "temperature_depart": annonce.get("temperature_depart"),
        "ecart_depart": annonce.get("ecart_depart"),
        "chauffes": annonce.get("chauffes"),
        "bornee": bool(annonce.get("bornee")),
        "raison": str(annonce.get("raison") or ""),
    }
    if not estimation["disponible"]:
        return (*reglages, estimation)
    return duree, besoin, estimation


def _donnees_de_chauffe(r):
    """Début du détail : d'où viennent la durée et le besoin du ballon."""
    estimation = r.get("estimation") or {}
    if estimation.get("disponible"):
        ballon = (
            f"ballon à {estimation['temperature']:g} °C".replace(".", ",")
            if isinstance(estimation.get("temperature"), (int, float))
            else "état du ballon"
        )
        ecart = estimation.get("ecart_depart")
        depart = estimation.get("temperature_depart")
        if isinstance(ecart, (int, float)) and ecart and isinstance(depart, (int, float)):
            ballon += (
                f", attendu à {depart:g} °C au départ ({ecart:+g} °C en moyenne "
                f"entre le calcul et la chauffe)"
            ).replace(".", ",")
        texte = (
            f"Données : {ballon} → durée de chauffe estimée {r['duree_min']} min"
            f"{' (ramenée à la borne réglée)' if estimation.get('bornee') else ''} ; "
            f"besoin du ballon estimé {r['besoin_kwh']:.2f} kWh"
        )
        if estimation.get("chauffes"):
            texte += f" (d'après {estimation['chauffes']} chauffes mesurées)"
        return texte

    texte = (
        f"Données : saison {r['saison']} → durée de chauffe {r['duree_min']} min ; "
        f"besoin du ballon {r['besoin_kwh']:.2f} kWh"
    )
    if estimation.get("raison"):
        texte += (
            f" (réglages du module : pas d'estimation d'après le ballon — "
            f"{estimation['raison']})"
        )
    return texte


def _meilleur_creneau(points, duree_min, talon_kwh_h, besoin_kwh, mode="faible",
                      exiger_surplus=True):
    """Créneau de ``duree_min`` retenu, selon le réglage « ajustement ».

    Sur chaque fenêtre possible (pas Solcast de 30 min, ``points`` daté au
    milieu du pas) :
        production = somme(kW × 0,5 h)
        surplus    = production − talon maison sur la durée
        import     = besoin du ballon − surplus  (borné à 0)

    Deux critères de choix :

    - ``faible`` : l'import le plus faible ; à import égal, la fenêtre la
      plus tôt. Dès que le solaire couvre le besoin, plusieurs fenêtres
      sont à zéro et c'est donc la première qui gagne.
    - ``max`` : le surplus le plus élevé, c'est-à-dire le pic de production.
      La chauffe se cale sur le meilleur moment de la journée même si une
      fenêtre plus tôt aurait suffi — on maximise la part autoconsommée et
      on garde de la marge si la prévision est trop optimiste.

    ``exiger_surplus`` : par défaut, une journée sans le moindre surplus ne
    donne aucun créneau — chauffer de jour n'aurait alors aucun intérêt face
    aux heures creuses. En mode « jour », où les heures creuses ne sont plus
    accessibles, on retient au contraire le moins mauvais créneau.

    Retourne {debut, fin, production_kwh, surplus_kwh, import_kwh,
    couvert_kwh} ou None si aucune fenêtre complète n'est disponible.
    """
    n = max(1, math.ceil(duree_min / 30))
    if len(points) < n:
        return None

    duree_h = n * 0.5
    talon_kwh = talon_kwh_h * duree_h

    best = None
    for i in range(len(points) - n + 1):
        fenetre = points[i:i + n]
        production = sum(kw * 0.5 for _t, kw in fenetre)
        surplus = max(0.0, production - talon_kwh)
        importe = max(0.0, besoin_kwh - surplus)

        # Les points étant triés, ne remplacer que sur amélioration stricte
        # revient à garder la fenêtre la plus tôt en cas d'égalité.
        if mode == "max":
            # Le surplus est borné à 0 : par temps couvert toutes les
            # fenêtres sont à égalité, et sans second critère on garderait
            # bêtement la première. On départage alors sur la production.
            meilleur = (
                best is None
                or surplus > best["surplus_kwh"] + 1e-9
                or (abs(surplus - best["surplus_kwh"]) <= 1e-9
                    and production > best["production_kwh"] + 1e-9)
            )
        else:
            # À import égal — cas fréquent quand tout est couvert, mais aussi
            # quand rien ne l'est — on départage sur la production, sinon
            # « le moins mauvais créneau » serait simplement le premier.
            meilleur = (
                best is None
                or importe < best["import_kwh"] - 1e-9
                or (abs(importe - best["import_kwh"]) <= 1e-9
                    and best["import_kwh"] > 0
                    and production > best["production_kwh"] + 1e-9)
            )

        if meilleur:
            best = {
                "debut": fenetre[0][0] - timedelta(minutes=15),
                "fin": fenetre[-1][0] + timedelta(minutes=15),
                "production_kwh": production,
                "surplus_kwh": surplus,
                "import_kwh": importe,
                "couvert_kwh": min(besoin_kwh, surplus),
                "talon_kwh": talon_kwh,
                "duree_h": duree_h,
            }
    if best is None:
        return None
    if exiger_surplus and best["surplus_kwh"] <= 0:
        return None  # aucun surplus exploitable : chauffe de jour sans intérêt
    return best


def _tarifs():
    """(prix_hp, prix_hc, couleur) du jour, ou None.

    Vient du besoin ``tarifs_jour``. Sans liaison ou sans tarif connu :
    ``None``, et l'arbitrage jour/nuit est abandonné au profit du repli
    décrit dans ``detail_texte``.
    """
    from core.liaisons import lire_besoin

    tarifs, _err = lire_besoin(MODULE, "tarifs_jour")
    if not tarifs:
        return None
    couleur = tarifs.get("couleur")
    prix = (tarifs.get("prix") or {}).get(couleur)
    if not prix:
        return None
    return prix["HP"], prix["HC"], couleur


def _hc_de_nuit(prix_hc, couleur):
    """(prix HC, couleur) de la chauffe de nuit.

    Le jour Tempo court de 6h à 6h : une chauffe à 04:00, calculée à 03:30,
    est facturée aux heures creuses de la VEILLE, pas à celles du jour qui
    commence à 6h. Calculée la veille au soir ou en journée pour la nuit
    suivante, elle relève au contraire de la couleur du jour. Sans couleur de
    la veille publiée, on garde le prix du jour.
    """
    from core.liaisons import lire_besoin

    tarifs, _err = lire_besoin(MODULE, "tarifs_jour")
    if not tarifs:
        return prix_hc, couleur
    try:
        heure_chauffe = int(str(api.heure_nuit()).split(":")[0])
    except (ValueError, TypeError):
        return prix_hc, couleur
    hc_fin = tarifs.get("hc_fin", 6)
    if heure_chauffe >= hc_fin or datetime.now().hour >= hc_fin:
        return prix_hc, couleur
    veille = tarifs.get("couleur_veille")
    prix = (tarifs.get("prix") or {}).get(veille)
    if not prix:
        return prix_hc, couleur
    return prix["HC"], veille


def detail_texte(r):
    """Explication lisible du calcul, coûts détaillés (Journal et onglet).

    Le détail ne raconte que ce qui a servi à décider. En arbitrage « jour »,
    les heures creuses ne sont pas accessibles : tout le raisonnement de
    comparaison HP/HC est donc omis, il ne ferait qu'égarer la lecture.
    """
    jour_seul = r.get("arbitrage") == "jour"

    entete = f"{_donnees_de_chauffe(r)} ; talon maison {r['talon_kwh_h']:.2f} kWh/h"
    if jour_seul:
        entete += " ; arbitrage JOUR : les heures creuses sont passées, pas de comparaison."
    else:
        entete += f" ; optimisation {'activée' if r.get('optimiser') else 'désactivée'}."
    lignes = [entete]

    # --- Tarifs : seulement quand ils entrent dans la décision ---
    if not jour_seul:
        if r.get("couleur"):
            lignes.append(
                f"Tarifs du jour ({r['couleur']}) : HP {r['prix_hp']:.4f} €/kWh, "
                f"HC {r['prix_hc']:.4f} €/kWh"
                + (
                    f" (couleur de la veille : {r['couleur_hc']})."
                    if r.get("couleur_hc") not in (None, r["couleur"])
                    else "."
                )
            )
        else:
            lignes.append(
                "Tarifs indisponibles (besoin « tarifs_jour » non branché, "
                "ou couleur du jour inconnue) : aucun coût chiffrable."
            )

    # --- Créneau solaire ---
    if r.get("creneau"):
        c = r["creneau"]
        critere = (
            "pic de production, ajustement Max"
            if r.get("ajustement") == "max"
            else "import le plus faible, le plus tôt — ajustement Faible"
        )
        lignes.append(
            f"Créneau retenu ({critere}) "
            f"{c['debut'].astimezone():%H:%M}–{c['fin'].astimezone():%H:%M} "
            f"({c['duree_h']:.1f} h) : production prévue {c['production_kwh']:.2f} kWh "
            f"− talon maison {c['talon_kwh']:.2f} kWh "
            f"({r['talon_kwh_h']:.2f} × {c['duree_h']:.1f} h) "
            f"= surplus {c['surplus_kwh']:.2f} kWh disponible pour le ballon."
        )
    elif jour_seul:
        lignes.append(
            "Aucun créneau exploitable : plus de prévision pour la journée."
        )
    else:
        lignes.append(
            "Aucun créneau solaire exploitable aujourd'hui : la chauffe de jour "
            "n'est pas chiffrable."
        )

    if jour_seul:
        # En mode jour, un seul chiffre a du sens : ce qu'il faudra acheter.
        if r.get("creneau") is not None:
            c = r["creneau"]
            achat = (
                f"{c['import_kwh']:.2f} kWh restant à acheter au réseau"
                if c["import_kwh"] > 0
                else "aucun achat au réseau, le solaire couvre le besoin"
            )
            cout = ""
            if r.get("cout_jour") is not None:
                cout = f" — soit {r['cout_jour']:.3f} € en heures pleines"
            lignes.append(
                f"Bilan du créneau : {c['couvert_kwh']:.2f} kWh couverts par le "
                f"solaire, {achat}{cout}."
            )
    else:
        # --- Coût de la chauffe en journée ---
        if r.get("cout_jour") is not None and not r.get("creneau"):
            lignes.append(
                f"COÛT JOUR (sans créneau solaire) : {r['besoin_kwh']:.2f} kWh "
                f"achetés au réseau en HP × {r['prix_hp']:.4f} € "
                f"→ {r['cout_jour']:.3f} €."
            )
        elif r.get("cout_jour") is not None:
            c = r["creneau"]
            lignes.append(
                f"COÛT JOUR ({c['debut'].astimezone():%H:%M}) : besoin "
                f"{r['besoin_kwh']:.2f} kWh − surplus {c['surplus_kwh']:.2f} kWh "
                f"= {c['import_kwh']:.2f} kWh à importer × {r['prix_hp']:.4f} € (HP) "
                f"→ {r['cout_jour']:.3f} € "
                f"({c['couvert_kwh']:.2f} kWh couverts par le solaire, gratuits)."
            )
        else:
            lignes.append("COÛT JOUR = non chiffrable.")

        # --- Coût de la chauffe de nuit ---
        if r.get("cout_nuit") is not None:
            lignes.append(
                f"COÛT NUIT ({r['heure_nuit']}) = {r['besoin_kwh']:.2f} kWh "
                f"achetés en HC × {r['prix_hc']:.4f} € → {r['cout_nuit']:.3f} €."
            )
        else:
            lignes.append("COÛT NUIT = non chiffrable.")

        # --- Comparaison et décision ---
        if r.get("cout_jour") is not None and r.get("cout_nuit") is not None:
            moins_cher = "JOUR" if r["cout_jour"] <= r["cout_nuit"] else "NUIT"
            lignes.append(
                f"Comparaison : jour {r['cout_jour']:.3f} € contre nuit "
                f"{r['cout_nuit']:.3f} € → le moins cher est la chauffe de "
                f"{moins_cher} (écart {r['gain']:.3f} €)."
            )
            if not r.get("optimiser"):
                lignes.append(
                    "Optimisation désactivée : la décision ignore ces coûts et "
                    "retient le créneau le plus productif."
                )
            elif r.get("jour_garde"):
                lignes.append(
                    f"Écart inférieur au seuil de {_cts(r.get('seuil_nuit_cts'))} "
                    "(réglage ecart_nuit_cts) : la chauffe reste en journée, une "
                    "éclaircie de plus que prévu suffit à l'effacer."
                )
            elif moins_cher == "NUIT" and r.get("seuil_nuit_cts"):
                lignes.append(
                    f"Écart d'au moins {_cts(r['seuil_nuit_cts'])} (réglage "
                    "ecart_nuit_cts) : les heures creuses l'emportent."
                )
        elif r.get("optimiser"):
            lignes.append(
                "Comparaison impossible : "
                + ("tarifs manquants. " if not r.get("couleur") else "")
                + ("pas de créneau solaire. " if not r.get("creneau") else "")
                + "Repli sur "
                + ("la nuit." if r.get("mode") == "nuit" else "le créneau solaire.")
            )

    if r.get("erreur"):
        lignes.append(f"Remarque : {r['erreur']}.")

    # Face au calcul précédent du jour : ce qui a bougé, ou ce qui n'a pas
    # bougé. Sans cette ligne, un recalcul qui déplace l'heure ne se relit pas.
    # Elle précède la décision, qui reste le dernier mot du détail.
    phrase = (r.get("comparaison") or {}).get("phrase")
    if phrase:
        lignes.append(f"RECALCUL : {phrase}")

    if r.get("heure"):
        raison = {
            "nuit": "chauffe en heures creuses",
            "solaire": "chauffe sur le créneau solaire",
        }.get(r.get("mode"), r.get("mode"))
        lignes.append(f"DÉCISION : démarrage à {r['heure']} — {raison}.")
    else:
        lignes.append(
            "DÉCISION : aucune heure retenue, la précédente est conservée."
        )
    return lignes


def _cts(valeur):
    """« 10 ct », « 2,5 ct » : un montant en centimes, à la française."""
    return f"{float(valeur or 0):g} ct".replace(".", ",")


def _nuit_gagne(cout_jour, cout_nuit, seuil_cts):
    """Les heures creuses l'emportent-elles sur le créneau solaire ?

    Il faut qu'elles soient moins chères, et d'au moins ``seuil_cts``
    centimes : « moins de 10 centimes d'écart » garde la journée, 10 tout
    rond bascule. À égalité de coût, la journée gagne toujours. La marge de
    1e-9 n'est là que pour l'arrondi des flottants.
    """
    ecart = cout_jour - cout_nuit
    return ecart > 0 and ecart >= max(0.0, seuil_cts) / 100 - 1e-9


def _serialiser(valeur):
    """Rend le résultat stockable en JSON (les créneaux portent des dates)."""
    if isinstance(valeur, datetime):
        return {"__dt__": valeur.isoformat()}
    if isinstance(valeur, dict):
        return {k: _serialiser(v) for k, v in valeur.items()}
    if isinstance(valeur, (list, tuple)):
        return [_serialiser(v) for v in valeur]
    return valeur


def _deserialiser(valeur):
    if isinstance(valeur, dict):
        if "__dt__" in valeur and len(valeur) == 1:
            try:
                return datetime.fromisoformat(valeur["__dt__"])
            except (ValueError, TypeError):
                return None
        return {k: _deserialiser(v) for k, v in valeur.items()}
    if isinstance(valeur, list):
        return [_deserialiser(v) for v in valeur]
    return valeur


def _lire_calcul(cle: str) -> dict | None:
    """Relit un calcul mémorisé, tel qu'il a été calculé.

    Args:
        cle: nom du réglage qui porte le calcul.

    Returns:
        Le calcul, ``quand`` converti en date, ou ``None`` s'il est absent ou
        illisible.
    """
    raw = get_setting(cle, module=MODULE)
    if not raw:
        return None
    try:
        precedent = _deserialiser(json.loads(raw))
    except (ValueError, TypeError):
        return None
    quand = precedent.get("quand")
    if isinstance(quand, str):
        try:
            precedent["quand"] = datetime.fromisoformat(quand)
        except ValueError:
            precedent["quand"] = None
    return precedent


def _precedent_calcul():
    """Le calcul mémorisé tel qu'il a été calculé, sans l'heure forcée à la main.

    ``dernier_resultat()`` fait primer la variable modifiable à la main : très
    bien pour l'affichage, faux pour comparer deux calculs entre eux. On relit
    donc la photo brute.
    """
    return _lire_calcul(CLE_DERNIER)


def comparaison_nuit_du_jour() -> dict | None:
    """Le dernier calcul de nuit chiffré aujourd'hui.

    Returns:
        Le calcul, ou ``None`` s'il n'y en a pas eu aujourd'hui.
    """
    calcul_nuit = _lire_calcul(CLE_COMPARAISON_NUIT)
    quand = (calcul_nuit or {}).get("quand")
    if not isinstance(quand, datetime) or quand.date() != date.today():
        return None
    return calcul_nuit


def _heure_creneau(creneau):
    """« HH:MM » du début d'un créneau, ou None."""
    if not creneau or not creneau.get("debut"):
        return None
    return creneau["debut"].astimezone().strftime("%H:%M")


def _nombre(valeur):
    try:
        return float(valeur)
    except (TypeError, ValueError):
        return None


def _ecarts_entrees(avant, apres):
    """Ce qui a bougé dans les données d'entrée entre deux calculs.

    On rapporte des écarts constatés, jamais une cause : « la prévision a été
    revue » se vérifie, « c'est à cause de la prévision » se devine. Les
    micro-variations sont tues — un dixième de kWh de surplus n'explique rien
    et noierait ce qui compte.
    """
    ecarts = []

    if avant.get("arbitrage") != apres.get("arbitrage") and apres.get("arbitrage") == "jour":
        ecarts.append("les heures creuses ne sont plus accessibles")

    av_c, ap_c = avant.get("creneau"), apres.get("creneau")
    if av_c and ap_c:
        if _heure_creneau(av_c) != _heure_creneau(ap_c):
            ecarts.append(
                f"meilleur créneau {_heure_creneau(av_c)} → {_heure_creneau(ap_c)}"
            )
        av_s, ap_s = _nombre(av_c.get("surplus_kwh")), _nombre(ap_c.get("surplus_kwh"))
        if av_s is not None and ap_s is not None and abs(ap_s - av_s) >= 0.05:
            ecarts.append(f"surplus prévu {av_s:.2f} → {ap_s:.2f} kWh")
    elif av_c and not ap_c:
        ecarts.append("plus aucun créneau exploitable")
    elif ap_c and not av_c:
        ecarts.append("un créneau exploitable est réapparu")

    av_b, ap_b = _nombre(avant.get("besoin_kwh")), _nombre(apres.get("besoin_kwh"))
    if av_b is not None and ap_b is not None and abs(ap_b - av_b) >= 0.05:
        ecarts.append(f"besoin du ballon {av_b:.2f} → {ap_b:.2f} kWh")

    av_t = _nombre((avant.get("estimation") or {}).get("temperature"))
    ap_t = _nombre((apres.get("estimation") or {}).get("temperature"))
    if av_t is not None and ap_t is not None and abs(ap_t - av_t) >= 0.5:
        ecarts.append(f"ballon à {av_t:.1f} → {ap_t:.1f} °C")

    av_coul, ap_coul = avant.get("couleur"), apres.get("couleur")
    if av_coul and ap_coul and av_coul != ap_coul:
        ecarts.append(f"couleur du jour {av_coul} → {ap_coul}")

    return ecarts


def _comparer(precedent, resultat):
    """Pourquoi l'heure a changé, ou pourquoi elle n'a pas bougé.

    Un recalcul qui déplace l'heure sans rien dire n'est pas vérifiable : on
    la subit au lieu de la lire. Cette comparaison existe pour qu'on puisse
    faire confiance au calcul — ou le prendre en défaut.

    Retourne ``{disponible, quand, heure_avant, heure_apres, change,
    conserve, sens, ecarts, phrase}``. ``phrase`` est la ligne prête à
    afficher ; le reste permet de la reconstruire autrement.
    """
    comparaison = {
        "disponible": False,
        "quand": None,
        "heure_avant": None,
        "heure_apres": resultat.get("heure"),
        "change": False,
        "conserve": False,
        "sens": None,
        "ecarts": [],
        "phrase": "Premier calcul de la journée.",
    }

    quand = (precedent or {}).get("quand")
    if not precedent or not isinstance(quand, datetime) or quand.date() != date.today():
        return comparaison

    avant = precedent.get("heure")
    apres = resultat.get("heure")
    comparaison.update({
        "disponible": True,
        "quand": quand,
        "heure_avant": avant,
        "ecarts": _ecarts_entrees(precedent, resultat),
    })
    ecarts = comparaison["ecarts"]
    depuis = f"depuis le calcul de {quand:%H:%M}"

    if apres is None:
        # Aucune heure nouvelle : tache_actualiser garde la précédente plutôt
        # que de laisser la variable vide. Il faut le dire, sinon l'écran
        # montre une heure que plus aucun calcul ne soutient.
        comparaison["conserve"] = True
        comparaison["heure_apres"] = avant
        motif = " ; ".join(ecarts) if ecarts else "aucun créneau exploitable"
        if avant:
            comparaison["phrase"] = (
                f"Heure de {avant} conservée {depuis} : {motif}."
            )
        else:
            comparaison["phrase"] = f"Aucune heure retenue : {motif}."
    elif avant == apres:
        if ecarts:
            comparaison["phrase"] = (
                f"Inchangé {depuis} — {' ; '.join(ecarts)}, "
                f"sans changer le créneau retenu."
            )
        else:
            comparaison["phrase"] = (
                f"Inchangé {depuis} : mêmes données, même créneau retenu."
            )
    else:
        comparaison["change"] = True
        if avant:
            comparaison["sens"] = "avancé" if apres < avant else "repoussé"
            tete = f"{comparaison['sens'].capitalize()} de {avant} à {apres} {depuis}"
        else:
            tete = f"Heure retenue : {apres} — aucune n'avait été retenue à {quand:%H:%M}"
        suite = f" — {' ; '.join(ecarts)}" if ecarts else ""
        comparaison["phrase"] = f"{tete}{suite}."

    return comparaison


def _enregistrer_calcul(cle: str, resultat: dict) -> None:
    """Écrit un calcul daté dans un réglage du module."""
    charge = _serialiser(dict(resultat))
    charge["quand"] = datetime.now().isoformat()
    set_setting(cle, json.dumps(charge), module=MODULE)


def memoriser(resultat):
    """Enregistre le résultat d'un calcul comme référence courante."""
    _enregistrer_calcul(CLE_DERNIER, resultat)
    return resultat


def _memoriser_comparaison_nuit(resultat: dict) -> None:
    """Garde à part un calcul de nuit chiffré, pour l'afficher en journée."""
    if resultat["arbitrage"] == "nuit" and resultat["cout_nuit"] is not None:
        _enregistrer_calcul(CLE_COMPARAISON_NUIT, resultat)


def _resultat_vide(erreur):
    """Résultat neutre quand aucun calcul n'est disponible.

    Toutes les clés attendues par les gabarits sont présentes : un bloc de
    tableau de bord ne doit pas tomber en erreur parce que le calcul n'a pas
    encore été lancé.
    """
    vide = dict.fromkeys(
        ("heure", "mode", "creneau", "saison", "duree_min", "optimiser",
         "heure_nuit", "besoin_kwh", "talon_kwh_h", "cout_jour", "cout_nuit",
         "gain", "couleur", "prix_hp", "prix_hc", "part_solaire_kwh",
         "part_reseau_kwh", "estimation", "seuil_nuit_cts", "couleur_hc")
    )
    vide.update({
        "jour_garde": False,
        "comparaison": None,
        "detail": [], "erreur": erreur, "quand": None,
        "perime": False, "jamais_calcule": True,
        "arbitrage": "nuit", "ajustement": "faible",
    })
    return vide


def dernier_resultat():
    """Dernier calcul mémorisé, ou un résultat vide si aucun.

    C'est la source unique de vérité du module : tableau de bord, infos et
    déclencheurs lisent ceci, jamais un calcul refait à la volée. La clé
    ``quand`` donne la date du calcul, et ``perime`` indique qu'il date d'un
    autre jour (l'heure retenue ne veut alors plus rien dire).
    """
    raw = get_setting(CLE_DERNIER, module=MODULE)
    if not raw:
        # Même sans calcul mémorisé, une heure saisie à la main doit être
        # rendue : c'est elle la valeur de référence.
        return _appliquer_variable(
            _resultat_vide("aucun calcul effectué : lancer l'action « recalculer »")
        )
    try:
        charge = json.loads(raw)
    except (ValueError, TypeError):
        return _appliquer_variable(_resultat_vide("dernier calcul illisible"))

    resultat = _deserialiser(charge)
    quand = resultat.get("quand")
    resultat["quand"] = datetime.fromisoformat(quand) if quand else None
    resultat["jamais_calcule"] = False
    resultat["perime"] = bool(
        resultat["quand"] and resultat["quand"].date() != date.today()
    )
    return _appliquer_variable(resultat)


def _appliquer_variable(resultat):
    """Fait primer la variable ``heure_demarrage_chauffe_eau`` sur le calcul.

    La variable est la seule valeur modifiable à la main (onglet
    Configuration) et c'est elle que lisent les scénarios : elle doit donc
    aussi être celle qu'affichent le tableau de bord et l'onglet, sinon on
    corrige l'heure quelque part et l'écran continue d'en montrer une autre.

    Le reste du résultat (créneau, coûts, détail) vient toujours du dernier
    calcul : ``heure_calculee`` conserve la valeur qu'il avait retenue et
    ``heure_forcee`` signale l'écart.
    """
    forcee = str(get_variable(VARIABLE_HEURE) or "").strip()
    resultat["heure_calculee"] = resultat.get("heure")
    resultat["heure_forcee"] = bool(forcee and forcee != resultat.get("heure"))
    if forcee:
        resultat["heure"] = forcee
    return resultat


def calculer(tracer=False, arbitrage="nuit"):
    """Retourne un dict décrivant la décision.

    {heure, mode, saison, duree_min, estimation, creneau, cout_jour,
     cout_nuit, part_solaire_kwh, part_reseau_kwh, gain, couleur, erreur,
     detail}
    ``estimation`` : d'où viennent ``duree_min`` et ``besoin_kwh`` — voir
    ``_duree_et_besoin``.
    ``mode`` : "solaire" (créneau du jour) ou "nuit" (heure creuse).
    ``tracer`` : écrit le détail du calcul dans le Journal (tâche périodique
    et bouton Recalculer ; pas à chaque affichage de page).

    ``arbitrage`` :

    - ``"nuit"`` (défaut) : on chiffre la chauffe de nuit en heures creuses
      et, si « optimiser » est coché, elle l'emporte quand elle fait gagner
      au moins ``ecart_nuit_cts`` — en dessous, la journée est gardée et
      ``jour_garde`` le signale.
    - ``"jour"`` : les heures creuses ne sont plus accessibles — typiquement
      un recalcul lancé en matinée. Aucune comparaison avec la nuit, on
      retient le meilleur créneau solaire restant. Et si la journée n'offre
      aucun surplus, on prend le moins mauvais créneau plutôt que de
      renvoyer à une nuit déjà passée.
    """
    arbitrage = "jour" if str(arbitrage).lower() == "jour" else "nuit"
    precedent = _precedent_calcul()
    duree_min, besoin, estimation = _duree_et_besoin()
    resultat = {
        "saison": api.saison(),
        "duree_min": duree_min,
        "estimation": estimation,
        "arbitrage": arbitrage,
        "optimiser": api.optimiser() and arbitrage == "nuit",
        "heure_nuit": api.heure_nuit(),
        "besoin_kwh": besoin,
        "talon_kwh_h": api.conso_min_maison(),
        "creneau": None,
        "cout_jour": None,
        "cout_nuit": None,
        "gain": None,
        "couleur": None,
        "erreur": "",
        # Écart en dessous duquel la nuit, même moins chère, ne gagne pas —
        # et le drapeau qui dit que c'est ce qui s'est passé.
        "seuil_nuit_cts": api.ecart_nuit_cts(),
        "jour_garde": False,
    }

    # --- 1. Créneau solaire du jour (si prévisions disponibles) ---
    # L'origine des prévisions (appel réel ou cache de test) n'est plus
    # remontée ici : elle appartient au module qui les fournit, et son onglet
    # l'affiche déjà. Ce module ne sait plus d'où vient la courbe — c'est
    # exactement le but.
    points, err = _forecast_points()
    resultat["ajustement"] = api.ajustement()
    creneau = (
        _meilleur_creneau(points, duree_min, resultat["talon_kwh_h"], besoin,
                          mode=resultat["ajustement"],
                          # En mode « jour », on chauffe même sans surplus.
                          exiger_surplus=(arbitrage == "nuit"))
        if points else None
    )
    resultat["creneau"] = creneau
    if err:
        resultat["erreur"] = err
    elif creneau is None:
        resultat["erreur"] = (
            "aucun créneau exploitable : plus de prévision pour la journée"
            if arbitrage == "jour"
            else "aucun créneau solaire exploitable aujourd'hui"
        )
    elif arbitrage == "jour" and creneau["surplus_kwh"] <= 0:
        resultat["erreur"] = (
            "aucun surplus solaire aujourd'hui : créneau le moins coûteux retenu"
        )

    # --- 2. Coûts (chiffrés dès que les tarifs sont disponibles) ---
    tarifs = _tarifs()
    if tarifs is not None:
        prix_hp, prix_hc, couleur = tarifs
        prix_hc, couleur_hc = _hc_de_nuit(prix_hc, couleur)
        resultat.update({
            "couleur": couleur,
            "prix_hp": prix_hp,
            "prix_hc": prix_hc,
            "couleur_hc": couleur_hc,
            # La chauffe de nuit est toujours chiffrable : tout en HC
            "cout_nuit": besoin * prix_hc,
        })
        if creneau is not None:
            # Coût de jour = uniquement ce qui est acheté au réseau en HP :
            # le solaire autoconsommé est gratuit.
            resultat.update({
                "part_solaire_kwh": creneau["couvert_kwh"],
                "part_reseau_kwh": creneau["import_kwh"],
                "cout_jour": creneau["import_kwh"] * prix_hp,
            })
            resultat["gain"] = abs(resultat["cout_jour"] - resultat["cout_nuit"])
        elif arbitrage == "nuit":
            # Aucun créneau solaire exploitable : chauffer de jour, c'est
            # tout acheter au réseau en heures pleines. On le chiffre quand
            # même, pour que la comparaison avec la nuit reste lisible ; la
            # décision, elle, bascule déjà sur les heures creuses (étape 3).
            resultat.update({
                "part_solaire_kwh": 0.0,
                "part_reseau_kwh": besoin,
                "cout_jour": besoin * prix_hp,
            })
            resultat["gain"] = abs(resultat["cout_jour"] - resultat["cout_nuit"])

    # --- 3. Décision ---
    heure_solaire = creneau["debut"].astimezone().strftime("%H:%M") if creneau else None

    if creneau is None and arbitrage == "jour":
        # Journée finie ou prévisions absentes : on ne peut rien proposer, et
        # renvoyer à une nuit déjà passée n'aurait aucun sens.
        resultat["mode"] = "solaire"
        resultat["heure"] = None
    elif creneau is None:
        # Pas de chauffe solaire possible : repli heures creuses
        resultat["mode"] = "nuit"
        resultat["heure"] = api.heure_nuit()
    elif not resultat["optimiser"]:
        # Optimisation désactivée : le créneau le plus productif gagne
        resultat["mode"] = "solaire"
        resultat["heure"] = heure_solaire
    elif resultat["cout_jour"] is None:
        # Optimisation demandée mais tarifs manquants : on garde le solaire
        resultat["mode"] = "solaire"
        resultat["heure"] = heure_solaire
        if not resultat["erreur"]:
            resultat["erreur"] = "tarifs indisponibles : arbitrage par le coût impossible"
    elif _nuit_gagne(resultat["cout_jour"], resultat["cout_nuit"],
                     resultat["seuil_nuit_cts"]):
        resultat["mode"] = "nuit"
        resultat["heure"] = api.heure_nuit()
    else:
        resultat["mode"] = "solaire"
        resultat["heure"] = heure_solaire
        # La nuit coûtait un peu moins, mais pas assez pour quitter le soleil.
        resultat["jour_garde"] = resultat["cout_nuit"] < resultat["cout_jour"]

    # Comparé au calcul précédent du jour, avant que celui-ci ne l'écrase.
    resultat["comparaison"] = _comparer(precedent, resultat)
    return _finaliser(resultat, tracer)


def _finaliser(resultat, tracer):
    """Ajoute le détail lisible, mémorise le résultat et le journalise."""
    resultat["detail"] = detail_texte(resultat)
    if tracer:
        journal(
            "Calcul de l'heure de démarrage — " + " ".join(resultat["detail"]),
            module=api.MODULE,
        )
    # Tout calcul devient la nouvelle référence lue par le reste de l'appli.
    memoriser(resultat)
    _memoriser_comparaison_nuit(resultat)
    resultat["quand"] = datetime.now()
    resultat["perime"] = False
    resultat["jamais_calcule"] = False
    return resultat
