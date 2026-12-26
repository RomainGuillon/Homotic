# Copyright (c) 2026 Romain Guillon
#
# Distribué sous licence MIT. Vous pouvez utiliser, modifier et
# redistribuer ce fichier, y compris commercialement, à condition de
# conserver la présente mention de copyright.
# Voir le fichier LICENSE à la racine du dépôt.

"""Lecture seule de l'état du logement, pour un écran externe (widget Xeneon Edge).

Une seule route, ``/api/widget/``, derrière la connexion habituelle
d'Homotic : elle ne contourne pas la sécurité et n'agit sur rien. Les valeurs
viennent des mêmes caches que le tableau de bord, donc l'appeler ne déclenche
pas plus de requêtes vers les appareils que d'afficher le tableau de bord.

Chaque module actif y apparaît sous son nom, avec ses valeurs, ou avec
``{"non_configure": true}`` ou ``{"erreur": "..."}``. Un module en panne ne
casse pas les autres.
"""

import importlib
import logging
from datetime import date, datetime, timedelta

from django.core.serializers.json import DjangoJSONEncoder
from django.http import JsonResponse
from django.views.decorators.http import require_GET

from .models import Module

journaux = logging.getLogger(__name__)


def _courbe(points):
    """[{end_at, kw}] -> [{"t": horodatage, "kw": puissance}]."""
    return [{"t": p["end_at"], "kw": p["kw"]} for p in (points or [])]


def _production_mesuree():
    """Production du jour comme l'affiche Homotic : cloud Enphase prolongé par l'Envoy local."""
    from modules.enphase.fonctions import info

    points = info.production_reelle()
    return [{"t": instant, "kw": kw} for instant, kw in (points or [])]


def _courbes_enphase():
    """Courbes du jour : production mesurée (cloud + Envoy), consommation du cloud si configuré."""
    from modules.enphase.fonctions import cloud

    production = _section(_production_mesuree)
    if not cloud.cloud_configured():
        return {"production": production, "consommation": []} if production else None
    consommation, _ts, _erreur = cloud.get_consumption_curve_cached()
    if not production:
        production = _courbe(cloud.get_production_curve_cached()[0])
    return {"production": production, "consommation": _courbe(consommation)}


def _section(lecteur, *arguments):
    """Valeur d'une partie facultative d'un module, ou None si elle echoue."""
    try:
        return lecteur(*arguments)
    except Exception as exc:  # une partie en panne ne doit pas faire perdre le reste du module
        journaux.warning("API widget : %s indisponible : %s", lecteur.__name__, exc)
        return None


def _enphase(api):
    donnees, ts, erreur = api.get_energy_cached()
    if donnees is None:
        return {"erreur": erreur}
    conso = donnees["consumption_w"]
    autonomie = round(100 * min(donnees["solar_to_house_w"] / conso, 1.0)) if conso > 0 else None
    conso_jour = donnees.get("consumption_wh_today") or 0.0
    autonomie_jour = None
    if conso_jour > 0:
        autoconso = max(conso_jour - (donnees.get("import_wh_today") or 0.0), 0.0)
        autonomie_jour = round(100 * min(autoconso / conso_jour, 1.0))
    return {
        "mesure_le": ts,
        "ancienne": bool(erreur),
        "production_w": donnees["production_w"],
        "consommation_w": conso,
        "reseau_import_w": donnees["grid_import_w"],
        "reseau_export_w": donnees["grid_export_w"],
        "solaire_vers_maison_w": donnees["solar_to_house_w"],
        "autonomie_pct": autonomie,
        "autonomie_jour_pct": autonomie_jour,
        "production_jour_wh": donnees["production_wh_today"],
        "consommation_jour_wh": donnees["consumption_wh_today"],
        "import_jour_wh": donnees["import_wh_today"],
        "export_jour_wh": donnees["export_wh_today"],
        "courbes": _section(_courbes_enphase),
    }


def _tempo(api):
    couleurs, _ts, erreur = api.get_colors_cached()
    saison, _ts_saison, _erreur_saison = api.get_season_cached()
    maintenant = datetime.now()
    couleur = api.color_of_moment(couleurs, maintenant)
    periode = api.current_period(maintenant)
    demain = couleurs.get(str(date.today() + timedelta(days=1)))
    prix = api.get_prices().get(couleur, {}).get(periode)
    return {
        "erreur": erreur,
        "couleur": api.COLORS.get(couleur, api.COLORS[None])["name"],
        "periode": "Heures creuses" if periode == "HC" else "Heures pleines",
        "prix_kwh": prix,
        "demain": api.COLORS.get(demain, api.COLORS[None])["name"],
        "jours_restants": (saison or {}).get("remaining"),
    }


def _chauffe_eau(api):
    donnees, ts, erreur = api.get_status_cached()
    if donnees is None:
        return {"erreur": erreur}
    return {
        "mesure_le": ts,
        "ancienne": bool(erreur),
        "eau_chaude_pct": donnees.get("hot_water_pct"),
        "douches_restantes": donnees.get("showers_remaining"),
        "douches_prevues": donnees.get("showers_expected"),
        "temperature": donnees.get("temperature"),
        "chauffe": api.is_heating(donnees.get("heating")),
        "boost": str(donnees.get("boost", "")).lower() == "on",
        "mode": donnees.get("mode"),
        "absence": api.is_absence(donnees),
        "absence_fin": donnees.get("absence_fin"),
    }


def _clim(api):
    unites, ts, erreur = api.get_units_cached()
    if not unites:
        return {"erreur": erreur}
    return {
        "mesure_le": ts,
        "ancienne": bool(erreur),
        "options": {
            "modes": [{"code": code, "libelle": libelle} for code, libelle in api.MODE_OPTIONS],
            "ventilations": list(api.FAN_OPTIONS),
            "balayages": list(api.SWING_OPTIONS),
            "temperature_min": api.TEMP_MIN,
            "temperature_max": api.TEMP_MAX,
        },
        "unites": [
            {
                "piece": u.get("room"),
                "nom": u.get("label"),
                "marche": bool(u.get("on")),
                "mode": u.get("mode"),
                "consigne": u.get("temperature"),
                "ventilation": u.get("fan_mode"),
                "balayage": u.get("swing"),
                "temperature_piece": u.get("room_temperature"),
            }
            for u in unites
        ],
    }


def _verisure(api):
    etat, ts, erreur = api.etat_cached()
    if etat is None:
        return {"erreur": erreur}
    return {
        "mesure_le": ts,
        "ancienne": bool(erreur),
        "etat": etat.get("cle"),
        "libelle": etat.get("libelle"),
        "change_le": etat.get("change_le"),
        "wifi": bool(etat.get("wifi")),
        "anomalies": len(etat.get("anomalies") or []),
    }


def _prises_tuya(api):
    prises, _ts, _erreur = api.get_plugs_cached()
    return [
        {
            "id": p.get("id"),
            "nom": p.get("name"),
            "en_ligne": p.get("online"),
            "code": p.get("switch_code"),
            "etat": bool(p.get("state")),
        }
        for p in (prises or [])
    ]


def _tuya(api):
    capteurs, ts, erreur = api.get_sensors_cached()
    if capteurs is None:
        return {"erreur": erreur}
    prises = _section(_prises_tuya, api)
    return {
        "mesure_le": ts,
        "ancienne": bool(erreur),
        "prises": prises or [],
        "capteurs": [
            {
                "en_ligne": c.get("online"),
                "nom": c.get("name"),
                "temperature": c.get("temperature"),
                "humidite": c.get("humidity"),
            }
            for c in capteurs
        ],
    }


def _arlo(api):
    etat, ts, erreur = api.etat_cached()
    if etat is None:
        return {"erreur": erreur}
    code = etat.get("code")
    cameras = etat.get("cameras") or []
    return {
        "mesure_le": ts,
        "ancienne": bool(erreur),
        "mode": api.MODES.get(code, code),
        "code_mode": code,
        "modes": etat.get("modes_possibles") or [],
        "cameras": [
            {
                "nom": c.get("nom"),
                "batterie": c.get("batterie"),
                "signal": c.get("signal"),
                "image": c.get("image"),
            }
            for c in cameras
        ],
    }


def _solcast(api):
    resume = api.get_summary()
    return {
        "aujourdhui_kwh": resume.get("today_kwh"),
        "demain_kwh": resume.get("tomorrow_kwh"),
        "prevision": [{"t": p["time"], "kw": p["pv_kw"]} for p in resume["periods"]],
    }


def _heure_demarrage(api):
    from modules.heure_demarrage.fonctions import calcul, machines

    ballon = calcul.dernier_resultat()
    plan = machines.dernier_resultat()
    creneau = ballon.get("creneau")
    return {
        "chauffe_eau": {
            "heure": ballon.get("heure"),
            "mode": ballon.get("mode"),
            "duree_min": ballon.get("duree_min"),
            "creneau": (
                {
                    "debut": creneau["debut"],
                    "fin": creneau["fin"],
                    "surplus_kwh": creneau.get("surplus_kwh"),
                }
                if creneau
                else None
            ),
            "calcule_le": ballon.get("quand"),
            "erreur": ballon.get("erreur"),
        },
        "machines": {
            "jamais_calcule": plan.get("jamais_calcule"),
            "perime": plan.get("perime"),
            "calcule_le": plan.get("quand"),
            "appareils": [
                {
                    "nom": groupe["nom"],
                    "cycles": [
                        {
                            "nom": c.get("nom_affiche") or c.get("libelle"),
                            "heure": c.get("heure"),
                            "conseil": c.get("conseil"),
                            "cout_cts": c.get("cout_c"),
                        }
                        for c in groupe["cycles"]
                    ],
                }
                for groupe in plan.get("par_appareil") or []
            ],
        },
    }


LECTEURS = {
    "enphase": _enphase,
    "tempo": _tempo,
    "chauffe_eau": _chauffe_eau,
    "clim": _clim,
    "verisure": _verisure,
    "tuya": _tuya,
    "arlo": _arlo,
    "solcast": _solcast,
    "heure_demarrage": _heure_demarrage,
}


def _lire_module(nom, lecteur):
    """Valeurs d'un module, ou la raison pour laquelle il n'en donne pas."""
    try:
        api = importlib.import_module(f"modules.{nom}.fonctions.api")
        if not getattr(api, "configured", lambda: True)():
            return {"non_configure": True}
        return lecteur(api)
    except Exception as exc:  # un module en panne ne doit pas casser les autres
        journaux.warning("API widget : module %s indisponible : %s", nom, exc)
        return {"erreur": "Données indisponibles"}


@require_GET
def etat_logement(request):
    """État de tous les modules actifs, en JSON."""
    actifs = Module.objects.filter(enabled=True).values_list("name", flat=True)
    modules = {
        nom: _lire_module(nom, LECTEURS[nom]) for nom in actifs if nom in LECTEURS
    }
    return JsonResponse(
        {"modules": modules, "produit_le": datetime.now()},
        json_dumps_params={"ensure_ascii": False},
        encoder=DjangoJSONEncoder,
    )

