# Copyright (c) 2026 Romain Guillon
#
# Distribué sous licence MIT. Vous pouvez utiliser, modifier et
# redistribuer ce fichier, y compris commercialement, à condition de
# conserver la présente mention de copyright.
# Voir le fichier LICENSE à la racine du dépôt.

"""Événements du module Climatisation : appuis sur les boutons de l'onglet."""

from core.scenarios_engine import on_module_event

from .api import slug
from .info import _cached_units


def nommer_evenement(piece: str, allume: bool) -> str:
    """Nom technique de l'appui sur Allumer ou Éteindre pour une pièce."""
    return f"{'allumer' if allume else 'eteindre'}_{piece}"


def construire_evenements() -> list[dict[str, str]]:
    """Catalogue des appuis proposés, deux par climatisation détectée."""
    evenements = []
    for unite in _cached_units():
        libelle = unite.get("label", "")
        piece = unite.get("room") or slug(libelle)
        for allume, bouton in ((True, "Allumer"), (False, "Éteindre")):
            evenements.append(
                {
                    "nom": nommer_evenement(piece, allume),
                    "description": f"Bouton {bouton} de « {libelle} »",
                }
            )
    return evenements


def signaler_appui(piece: str, allume: bool) -> None:
    """Lance les scénarios liés à l'appui sur Allumer ou Éteindre."""
    on_module_event("clim", nommer_evenement(piece, allume))
