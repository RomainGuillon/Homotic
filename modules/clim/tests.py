# Copyright (c) 2026 Romain Guillon
#
# Distribué sous licence MIT. Vous pouvez utiliser, modifier et
# redistribuer ce fichier, y compris commercialement, à condition de
# conserver la présente mention de copyright.
# Voir le fichier LICENSE à la racine du dépôt.

"""Tests du module Climatisation : conversion des states Overkiz en valeurs
de commande.

Le state et la commande globalControl n'utilisent pas le même vocabulaire
(autoCooling contre auto, swing contre une direction...). Une valeur de state
renvoyée telle quelle à la commande est refusée par Hi-Kumo
(INCOMPATIBLE_VALUE) : c'est ce qui empêchait d'allumer les unités.
"""

from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from core.models import Scenario
from core.scenarios_engine import on_module_event

from .fonctions import api, evenements


def _appareil(**valeurs):
    """Faux device Overkiz portant les states donnés (clés de STATE_MAP)."""
    states = {
        api.STATE_MAP[cle]: SimpleNamespace(value=valeur)
        for cle, valeur in valeurs.items()
    }
    return SimpleNamespace(label="Chambre", device_url="io://1/2", states=states)


class ConversionMode(SimpleTestCase):

    def test_auto_refroidissement_devient_auto(self):
        self.assertEqual(api.mode_state_to_command("autoCooling"), "auto")

    def test_auto_chauffage_devient_auto(self):
        self.assertEqual(api.mode_state_to_command("autoHeating"), "auto")

    def test_mode_de_commande_inchange(self):
        for valeur in api.MODES_FR:
            self.assertEqual(api.mode_state_to_command(valeur), valeur)

    def test_absence_de_state(self):
        self.assertIsNone(api.mode_state_to_command(None))


class ConversionVentilation(SimpleTestCase):

    def test_abreviations(self):
        self.assertEqual(api.fan_state_to_command("hi"), "high")
        self.assertEqual(api.fan_state_to_command("med"), "medium")
        self.assertEqual(api.fan_state_to_command("lo"), "low")

    def test_valeur_de_commande_inchangee(self):
        for valeur in api.FAN_OPTIONS:
            self.assertEqual(api.fan_state_to_command(valeur), valeur)


class ExtractionEtat(SimpleTestCase):

    def test_etat_ramene_aux_valeurs_de_commande(self):
        statut = api._extract_status(_appareil(
            power="off", temperature=25, fan_mode="hi", mode="autoCooling",
            swing="swing", leave_home="off", room_temperature=18,
        ))
        self.assertEqual(statut["mode"], "auto")
        self.assertEqual(statut["fan_mode"], "high")
        self.assertEqual(statut["swing"], "both")
        self.assertFalse(statut["on"])


class CatalogueDesAppuis(SimpleTestCase):

    def test_deux_appuis_par_unite(self):
        unites = [{"room": "chambre", "label": "Chambre"}]
        with patch.object(evenements, "_cached_units", return_value=unites):
            noms = [e["nom"] for e in evenements.construire_evenements()]
        self.assertEqual(noms, ["allumer_chambre", "eteindre_chambre"])

    def test_aucune_unite(self):
        with patch.object(evenements, "_cached_units", return_value=[]):
            self.assertEqual(evenements.construire_evenements(), [])


class DeclenchementParAppui(TestCase):

    def _creer(self, nom, evenement, actif=True):
        trigger = {"type": "evenement", "module": "clim", "nom": evenement}
        return Scenario.objects.create(
            name=nom, enabled=actif, definition={"trigger": trigger}
        )

    def test_lance_seulement_le_scenario_du_bouton_appuye(self):
        attendu = self._creer("on", "allumer_chambre")
        self._creer("off", "eteindre_chambre")
        self._creer("inactif", "allumer_chambre", actif=False)
        with patch("core.scenarios_engine.run_scenario_async") as lancer:
            self.assertEqual(on_module_event("clim", "allumer_chambre"), 1)
        self.assertEqual(lancer.call_args.args[0], attendu)


class BoutonsDeLOnglet(SimpleTestCase):

    def _appuyer(self, on, erreur=None):
        from django.test import RequestFactory

        from .onglet import views

        requete = RequestFactory().post(
            "/", {"action": "power", "room": "chambre", "on": on}
        )
        with (
            patch.object(views.api, "set_unit", side_effect=erreur),
            patch.object(views.evenements, "signaler_appui") as signaler,
            patch.object(views, "messages"),
            patch.object(views, "redirect"),
        ):
            views.onglet(requete)
        return signaler

    def test_allumer_signale_l_appui(self):
        self._appuyer("1").assert_called_once_with("chambre", True)

    def test_eteindre_signale_l_appui(self):
        self._appuyer("0").assert_called_once_with("chambre", False)

    def test_commande_en_echec_ne_signale_rien(self):
        self._appuyer("1", erreur=RuntimeError("hors ligne")).assert_not_called()

