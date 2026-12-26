# Copyright (c) 2026 Romain Guillon
#
# Distribué sous licence MIT. Vous pouvez utiliser, modifier et
# redistribuer ce fichier, y compris commercialement, à condition de
# conserver la présente mention de copyright.
# Voir le fichier LICENSE à la racine du dépôt.

"""Tests du socle.

Le plus important est ``IndependanceDesModules`` : sans lui, la règle « un
module ne connaît que le socle » se reperdra au premier dépannage pressé.
Un import direct est toujours plus rapide à écrire qu'un besoin déclaré —
c'est justement pour ça qu'il faut une barrière automatique.
"""

import ast
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase
from django.urls import reverse

from core import scenarios_engine
from core.models import LogEntry, Scenario


def _modules_dir():
    return Path(settings.MODULES_DIR)


def connecte(client, identifiant="testeur", mot_de_passe="mot-de-passe-de-test"):
    """Crée un compte et ouvre une session : l'application est fermée par
    défaut depuis l'ajout de ``LoginRequiredMiddleware``."""
    from django.contrib.auth.models import User

    User.objects.create_user(username=identifiant, password=mot_de_passe)
    client.login(username=identifiant, password=mot_de_passe)


def _imports_de_modules(fichier):
    """Noms de modules importés par un fichier : ``modules.<nom>...``."""
    try:
        arbre = ast.parse(fichier.read_text(encoding="utf-8"), filename=str(fichier))
    except SyntaxError:  # signalé ailleurs, pas le sujet de ce test
        return set()

    cibles = set()
    for noeud in ast.walk(arbre):
        if isinstance(noeud, ast.Import):
            for alias in noeud.names:
                cibles.add(alias.name)
        elif isinstance(noeud, ast.ImportFrom) and noeud.module and noeud.level == 0:
            cibles.add(noeud.module)

    return {
        c.split(".")[1]
        for c in cibles
        if c.startswith("modules.") and len(c.split(".")) > 1
    }


class IndependanceDesModules(TestCase):
    """Aucun module ne doit en importer un autre.

    Les échanges passent par les liaisons (BESOINS + INFOS typées), voir
    ``docs/09-liaisons-entre-modules.md``. Un import direct recrée un
    couplage au nom du module, interdit de désactiver le fournisseur, et
    peut refermer un cycle d'imports.
    """

    def test_aucun_import_croise(self):
        fautes = []
        base = _modules_dir()
        for fichier in sorted(base.rglob("*.py")):
            if "__pycache__" in fichier.parts:
                continue
            proprietaire = fichier.relative_to(base).parts[0]
            for cible in _imports_de_modules(fichier):
                if cible != proprietaire:
                    fautes.append(
                        f"{fichier.relative_to(base)} importe « {cible} » — "
                        f"passer par un BESOIN déclaré dans conf.py"
                    )

        self.assertEqual(
            fautes,
            [],
            "Import croisé entre modules :\n  " + "\n  ".join(fautes),
        )


class ApplicationSansModules(TestCase):
    """L'application doit tenir debout sans aucun module, ou avec un module
    disparu du disque alors qu'il est encore activé en base.

    C'est le vrai test d'indépendance : « certaines fonctions ne marchent
    plus, mais rien ne plante et rien n'affiche de trace Python ».
    """

    PAGES = ["/", "/journal/", "/configuration/"]

    def setUp(self):
        """Recrée en base les modules réellement présents sur le disque.

        Sans ça, la base de test est vide de modules et les scénarios de
        panne ne prouveraient rien : on testerait un socle sans rien à
        casser. Les modules sont activés mais non configurés (aucune clé
        d'API dans la base de test) — c'est justement l'état le plus
        exposé.
        """
        from core.models import Module
        from core.modules_registry import scan_modules

        # Toutes les pages exigent une session (LoginRequiredMiddleware) :
        # sans ce compte, ces tests ne verifieraient plus que la redirection
        # vers le formulaire de connexion.
        connecte(self.client)

        for info in scan_modules():
            Module.objects.update_or_create(
                name=info["name"],
                defaults={
                    "label": info["onglet"],
                    "icon": info["icone"],
                    "description": info["description"],
                    "enabled": True,
                },
            )

    def _pages_ok(self, contexte):
        for url in self.PAGES:
            reponse = self.client.get(url)
            self.assertEqual(
                reponse.status_code, 200, f"{url} casse {contexte}"
            )

    def test_aucun_module_actif(self):
        from core.models import Module

        Module.objects.update(enabled=False)
        self._pages_ok("sans aucun module actif")

    def test_module_absent_du_disque(self):
        """Répertoire supprimé, ligne encore activée en base : le cas qui
        casse tout si le socle importe sans filet."""
        from core.models import LogEntry, Module

        Module.objects.create(
            name="fantome", label="Module fantôme", enabled=True
        )
        self._pages_ok("avec un module absent du disque")

        # Son onglet doit répondre une page, pas une erreur serveur
        self.assertEqual(self.client.get("/module/fantome/").status_code, 200)
        self.assertFalse(
            LogEntry.objects.filter(message__icontains="Traceback").exists()
        )

    def test_chaque_module_desactive_a_son_tour(self):
        from core.models import Module

        noms = list(Module.objects.values_list("name", flat=True))
        for nom in noms:
            with self.subTest(module=nom):
                Module.objects.filter(name=nom).update(enabled=False)
                self._pages_ok(f"sans le module « {nom} »")
                Module.objects.filter(name=nom).update(enabled=True)

    def test_onglet_de_module_en_erreur(self):
        """Un onglet qui explose est isolé : page d'erreur, pas de 500."""
        from unittest.mock import patch

        from core.models import LogEntry, Module

        nom = Module.objects.filter(enabled=True).values_list("name", flat=True).first()
        if not nom:
            self.skipTest("aucun module sur le disque")

        cible = f"modules.{nom}.onglet.views.onglet"
        with patch(cible, side_effect=RuntimeError("API injoignable")):
            reponse = self.client.get(f"/module/{nom}/")

        self.assertEqual(reponse.status_code, 200)
        self.assertContains(reponse, "API injoignable")
        self.assertTrue(
            LogEntry.objects.filter(module=nom, level=LogEntry.ERROR).exists()
        )

    def test_scenario_vers_un_module_absent(self):
        """Un scénario qui appelle un module disparu échoue proprement."""
        from core.models import Scenario
        from core.scenarios_engine import run_scenario

        scenario = Scenario.objects.create(
            name="test module absent",
            enabled=True,
            definition={
                "trigger": {"type": "manuel"},
                "conditions": [],
                "actions": [{
                    "type": "fonction", "module": "fantome",
                    "fonction": "fonctions.scenario.faire", "nom": "faire",
                }],
            },
        )
        self.assertFalse(run_scenario(scenario))  # pas d'exception
        scenario.refresh_from_db()
        self.assertIn("erreur", scenario.last_status)

    def test_besoin_dont_le_fournisseur_est_desactive(self):
        """Une liaison vers un module éteint donne une raison, pas un plantage."""
        from core.liaisons import lire_besoin, set_liaison
        from core.models import Module

        Module.objects.update_or_create(
            name="enphase", defaults={"label": "Énergie", "enabled": True}
        )
        Module.objects.update_or_create(
            name="tempo", defaults={"label": "Tempo", "enabled": False}
        )
        set_liaison("enphase", "tarifs_jour", "tempo.tarifs_jour")

        valeur, erreur = lire_besoin("enphase", "tarifs_jour")
        self.assertIsNone(valeur)
        self.assertIn("tempo", erreur)


class LiaisonsDeclarees(TestCase):
    """Tout besoin déclaré doit pouvoir être branché sur quelque chose."""

    def test_type_de_besoin_connu(self):
        from core.liaisons import TYPES, besoins_du_module

        base = _modules_dir()
        for d in sorted(p for p in base.iterdir() if p.is_dir()):
            for besoin in besoins_du_module(d.name):
                self.assertIn(
                    besoin["type"],
                    TYPES,
                    f"{d.name} : type « {besoin['type']} » inconnu "
                    f"pour le besoin « {besoin['nom']} »",
                )


class PurgeDuJournal(TestCase):
    """Le journal doit rester borné : il n'a longtemps eu aucune limite."""

    def _vieillir(self, entree, jours):
        """``created_at`` est en ``auto_now_add`` : on force la date en base."""
        from datetime import timedelta

        from django.utils import timezone

        from core.models import LogEntry

        LogEntry.objects.filter(pk=entree.pk).update(
            created_at=timezone.now() - timedelta(days=jours)
        )

    def test_purge_les_vieilles_entrees_et_garde_les_recentes(self):
        from core.models import LogEntry
        from core.services import journal, purger_journal

        vieille = journal("entrée ancienne")
        recente = journal("entrée récente")
        self._vieillir(vieille, 120)

        purger_journal(jours=90)

        self.assertFalse(LogEntry.objects.filter(pk=vieille.pk).exists())
        self.assertTrue(LogEntry.objects.filter(pk=recente.pk).exists())

    def test_retention_a_zero_ne_supprime_rien(self):
        """0 = purge désactivée, et surtout pas « tout effacer »."""
        from core.models import LogEntry
        from core.services import journal, purger_journal

        vieille = journal("entrée ancienne")
        self._vieillir(vieille, 5000)

        self.assertEqual(purger_journal(jours=0), 0)
        self.assertTrue(LogEntry.objects.filter(pk=vieille.pk).exists())

    def test_reglage_lu_depuis_la_base(self):
        from core.services import journal_jours_conserves, set_setting

        set_setting("journal_jours_conserves", "30")
        self.assertEqual(journal_jours_conserves(), 30)

        set_setting("journal_jours_conserves", "n'importe quoi")
        self.assertEqual(journal_jours_conserves(), 90)  # défaut si illisible

    def test_page_journal_regle_la_conservation(self):
        from core.models import LogEntry
        from core.services import journal, journal_jours_conserves

        connecte(self.client)
        vieille = journal("entrée ancienne")
        self._vieillir(vieille, 60)

        reponse = self.client.post("/journal/conservation/", {"jours": "30"})

        self.assertEqual(reponse.status_code, 302)
        self.assertEqual(journal_jours_conserves(), 30)
        self.assertFalse(LogEntry.objects.filter(pk=vieille.pk).exists())


class PurgeManuelleDuJournal(TestCase):
    """Le bouton de purge de l'onglet Journal.

    Une purge est irréversible : ce qui compte ici est moins qu'elle
    supprime que qu'elle ne supprime *que* ce qui était visé. Un module en
    boucle d'erreur doit pouvoir être nettoyé sans emporter l'historique du
    reste.
    """

    def setUp(self):
        connecte(self.client)

    def _entrees(self):
        from core.models import LogEntry
        from core.services import journal

        return {
            "err": journal("panne", module="enphase", level=LogEntry.ERROR),
            "info": journal("relevé", module="enphase"),
            "autre": journal("bascule", module="tuya"),
        }

    def test_purge_de_la_selection(self):
        from core.models import LogEntry

        e = self._entrees()
        self.client.post("/journal/purger/",
                         {"portee": "selection", "ids": [e["err"].pk, e["autre"].pk]})

        restants = set(LogEntry.objects.values_list("pk", flat=True))
        self.assertEqual(restants, {e["info"].pk})

    def test_purge_du_filtre_courant(self):
        from core.models import LogEntry

        e = self._entrees()
        self.client.post("/journal/purger/",
                         {"portee": "filtre", "module": "enphase", "level": "ERROR"})

        restants = set(LogEntry.objects.values_list("pk", flat=True))
        self.assertEqual(restants, {e["info"].pk, e["autre"].pk})

    def test_purge_totale(self):
        from core.models import LogEntry

        self._entrees()
        self.client.post("/journal/purger/", {"portee": "tout"})

        self.assertEqual(LogEntry.objects.count(), 0,
                         "un journal vidé doit rester vide, sans ligne de compte-rendu")

    def test_selection_vide_ne_supprime_rien(self):
        """Le bouton est désactivé côté navigateur, mais la vue ne doit pas
        interpréter « aucune ligne » comme « toutes les lignes »."""
        from core.models import LogEntry

        self._entrees()
        self.client.post("/journal/purger/", {"portee": "selection"})

        self.assertEqual(LogEntry.objects.count(), 3)

    def test_portee_inconnue_ne_supprime_rien(self):
        from core.models import LogEntry

        self._entrees()
        self.client.post("/journal/purger/", {"portee": "n'importe quoi"})

        self.assertEqual(LogEntry.objects.count(), 3)

    def test_module_purge_reste_selectionnable(self):
        """Le piège de la purge : le module disparaissait du filtre au moment
        précis où l'on voulait vérifier s'il réécrivait."""
        from core.models import LogEntry, Module

        Module.objects.create(name="enphase", label="Énergie", enabled=True)
        LogEntry.objects.all().delete()

        reponse = self.client.get("/journal/")

        noms = [m["nom"] for m in reponse.context["modules"]]
        self.assertIn("enphase", noms)
        self.assertContains(reponse, "enphase (Énergie)")

    def test_purge_refusee_en_get(self):
        from core.models import LogEntry

        self._entrees()
        self.assertEqual(self.client.get("/journal/purger/").status_code, 405)
        self.assertEqual(LogEntry.objects.count(), 3)


class AccesProtege(TestCase):
    """L'application est joignable depuis Internet : rien ne doit répondre
    sans session, et l'oubli d'un décorateur ne doit pas ouvrir une brèche.

    C'est le test qui compte le plus de ce fichier : une régression ici ne
    casse rien de visible, elle rend seulement le chauffe-eau pilotable par
    n'importe qui.
    """

    PUBLIQUES = ["/comptes/login/"]

    def test_visiteur_anonyme_redirige_vers_le_login(self):
        for url in ["/", "/journal/", "/configuration/"]:
            with self.subTest(url=url):
                reponse = self.client.get(url)
                self.assertEqual(reponse.status_code, 302, f"{url} répond sans session")
                self.assertIn("/comptes/login/", reponse["Location"])

    def test_page_de_login_accessible_sans_session(self):
        for url in self.PUBLIQUES:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_acces_une_fois_connecte(self):
        connecte(self.client)
        for url in ["/", "/journal/", "/configuration/"]:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_action_en_ecriture_refusee_sans_session(self):
        """Une redirection sur un GET ne prouve rien : ce sont les POST qui
        agissent sur le logement."""
        from core.models import Control
        from core.services import set_control_state

        control = Control.objects.create(
            type=Control.SWITCH, name="chauffe", label="Chauffe-eau"
        )
        set_control_state(control, False)

        reponse = self.client.post(f"/controle/{control.pk}/action/")

        self.assertEqual(reponse.status_code, 302)
        self.assertIn("/comptes/login/", reponse["Location"])
        control.refresh_from_db()
        self.assertFalse(control.is_on, "un anonyme a pu basculer un switch")

    def test_purge_du_journal_refusee_sans_session(self):
        """Effacer les traces est exactement ce que ferait un intrus."""
        from core.models import LogEntry
        from core.services import journal

        journal("trace à conserver")

        reponse = self.client.post("/journal/purger/", {"portee": "tout"})

        self.assertEqual(reponse.status_code, 302)
        self.assertIn("/comptes/login/", reponse["Location"])
        self.assertEqual(LogEntry.objects.count(), 1, "un anonyme a pu vider le journal")

    def test_l_application_reste_fermee_par_defaut(self):
        """La garantie tient au middleware, pas à un décorateur par vue :
        c'est lui qu'on surveille, car il couvre aussi les routes qui
        n'existent pas encore."""
        self.assertIn(
            "django.contrib.auth.middleware.LoginRequiredMiddleware",
            settings.MIDDLEWARE,
            "l'application n'est plus fermée par défaut",
        )

    def test_onglet_de_module_ferme_aussi(self):
        """Les onglets des modules sont des vues comme les autres — mais
        elles sont générées dynamiquement, donc faciles à oublier."""
        reponse = self.client.get("/module/chauffe_eau/")
        self.assertEqual(reponse.status_code, 302)
        self.assertIn("/comptes/login/", reponse["Location"])


class ParenthesageDesConditions(TestCase):
    """« A ET B ET (C OU D) » doit rester faux si A ou B est faux.

    Sans groupe, la liste plate se lit « (A ET B ET C) OU D » : D vrai à lui
    seul déclenchait le scénario, en ignorant tout le reste. C'est le piège
    que ces tests verrouillent — il ne se voit pas à la lecture de l'éditeur,
    seulement le jour où le scénario part au mauvais moment.
    """

    def _switch(self, nom, allume):
        from core.models import Control

        Control.objects.create(name=nom, type=Control.SWITCH, is_on=allume)
        return {"type": "switch", "controle": nom, "etat": "on"}

    def _conditions(self, a, b, c, d):
        """A ET B ET (C OU D)."""
        cond_a = self._switch("a", a)
        cond_b = self._switch("b", b)
        cond_c = self._switch("c", c)
        cond_d = self._switch("d", d)
        cond_b["lien"] = "et"
        return [
            cond_a,
            cond_b,
            {
                "type": "groupe",
                "lien": "et",
                "conditions": [cond_c, dict(cond_d, lien="ou")],
            },
        ]

    def test_table_de_verite(self):
        from core.scenarios_engine import check_conditions

        cas = {
            # (A, B, C, D): résultat attendu
            (True, True, True, False): True,
            (True, True, False, True): True,
            (True, True, True, True): True,
            (True, True, False, False): False,
            (False, True, True, True): False,   # le piège : D vrai ne suffit pas
            (True, False, False, True): False,
        }
        for (a, b, c, d), attendu in cas.items():
            with self.subTest(a=a, b=b, c=c, d=d):
                from core.models import Control

                Control.objects.all().delete()
                ok, _ = check_conditions(self._conditions(a, b, c, d))
                self.assertEqual(ok, attendu)

    def test_groupe_vide_est_neutre(self):
        """Un groupe qu'on vient d'ajouter ne doit pas bloquer le scénario."""
        from core.scenarios_engine import check_conditions

        ok, _ = check_conditions([{"type": "groupe", "conditions": []}])
        self.assertTrue(ok)

    def test_le_groupe_passe_la_validation(self):
        """Le moteur et la validation doivent connaître les mêmes types :
        c'est l'oubli qui a fait échouer le premier enregistrement."""
        from core.views_scenarios import _validate_conditions

        conds = [
            {"type": "switch", "controle": "a", "etat": "on"},
            {
                "type": "groupe",
                "lien": "et",
                "conditions": [
                    {"type": "switch", "controle": "c", "etat": "on"},
                    {"type": "switch", "controle": "d", "etat": "on", "lien": "ou"},
                ],
            },
        ]
        self.assertIsNone(_validate_conditions(conds))

    def test_groupe_vide_refuse_a_l_enregistrement(self):
        from core.views_scenarios import _validate_conditions

        self.assertIsNotNone(
            _validate_conditions([{"type": "groupe", "conditions": []}])
        )

    def test_groupe_dans_groupe_refuse(self):
        from core.views_scenarios import _validate_conditions

        conds = [{
            "type": "groupe",
            "conditions": [{"type": "groupe", "conditions": [
                {"type": "switch", "controle": "a", "etat": "on"}]}],
        }]
        self.assertIsNotNone(_validate_conditions(conds))


class RejeuDesScenarios(TestCase):
    """Un scénario ne se rejoue après un échec que si son réglage l'autorise."""

    def setUp(self):
        self.scenario = Scenario.objects.create(
            name="Prises", definition={"actions": [{"type": "journal", "message": "x"}]}
        )
        pause = patch.object(scenarios_engine.time_mod, "sleep")
        self.pause = pause.start()
        self.addCleanup(pause.stop)

    def _executer(self, effets, rejouer):
        self.scenario.rejouer_si_echec = rejouer
        self.scenario.save()
        with patch.object(scenarios_engine, "_run_action", side_effect=effets) as action:
            resultat = scenarios_engine.run_scenario(self.scenario)
        return resultat, action.call_count

    def test_pas_de_rejeu_par_defaut(self):
        self.assertFalse(Scenario.objects.get(pk=self.scenario.pk).rejouer_si_echec)
        resultat, appels = self._executer([RuntimeError("server busy")], rejouer=False)
        self.assertFalse(resultat)
        self.assertEqual(appels, 1)
        self.pause.assert_not_called()

    def test_rejoue_jusqu_au_succes(self):
        resultat, appels = self._executer(
            [RuntimeError("server busy"), "ok"], rejouer=True
        )
        self.assertTrue(resultat)
        self.assertEqual(appels, 2)
        self.pause.assert_called_once_with(scenarios_engine.PAUSE_ENTRE_ESSAIS_S)
        self.assertEqual(LogEntry.objects.filter(level=LogEntry.WARNING).count(), 1)
        self.assertFalse(LogEntry.objects.filter(level=LogEntry.ERROR).exists())

    def test_abandonne_apres_le_dernier_essai(self):
        resultat, appels = self._executer(RuntimeError("server busy"), rejouer=True)
        self.assertFalse(resultat)
        self.assertEqual(appels, scenarios_engine.ESSAIS_MAX)
        self.assertEqual(self.pause.call_count, scenarios_engine.ESSAIS_MAX - 1)
        erreur = LogEntry.objects.get(level=LogEntry.ERROR)
        self.assertIn("abandon", erreur.message)

    def test_conditions_non_remplies_ne_sont_pas_rejouees(self):
        self.scenario.definition["conditions"] = [{"type": "inconnue"}]
        resultat, appels = self._executer([], rejouer=True)
        self.assertFalse(resultat)
        self.assertEqual(appels, 0)
        self.pause.assert_not_called()

    def test_le_switch_de_configuration_bascule_le_reglage(self):
        connecte(self.client)
        url = reverse("core:scenario_rejouer", args=[self.scenario.pk])
        self.client.post(url)
        self.scenario.refresh_from_db()
        self.assertTrue(self.scenario.rejouer_si_echec)
        self.client.post(url)
        self.scenario.refresh_from_db()
        self.assertFalse(self.scenario.rejouer_si_echec)



class ApiWidget(TestCase):
    """Lecture seule de l'état du logement pour l'écran externe.

    Elle doit rester derrière la connexion, ne jamais agir sur rien, et un
    module en panne ne doit pas empêcher les autres de répondre.
    """

    def _activer(self, *noms):
        from core.models import Module

        for nom in noms:
            Module.objects.create(name=nom, label=nom, enabled=True)

    def _api_factice(self, configure=True):
        from types import SimpleNamespace

        return SimpleNamespace(configured=lambda: configure)

    def test_refusee_sans_session(self):
        reponse = self.client.get("/api/widget/")
        self.assertEqual(reponse.status_code, 302)
        self.assertIn("/comptes/login/", reponse["Location"])

    def test_aucune_ecriture(self):
        connecte(self.client)
        self.assertEqual(self.client.post("/api/widget/").status_code, 405)

    def test_sans_module_actif_la_liste_est_vide(self):
        connecte(self.client)
        reponse = self.client.get("/api/widget/")
        self.assertEqual(reponse.status_code, 200)
        self.assertEqual(reponse.json()["modules"], {})

    def test_un_module_actif_apparait_sous_son_nom(self):
        connecte(self.client)
        self._activer("tempo")
        from core import api_widget

        with patch.dict(api_widget.LECTEURS, {"tempo": lambda api: {"couleur": "Bleu"}}), patch(
            "core.api_widget.importlib.import_module", return_value=self._api_factice()
        ):
            reponse = self.client.get("/api/widget/")
        self.assertEqual(reponse.json()["modules"], {"tempo": {"couleur": "Bleu"}})

    def test_module_non_configure(self):
        connecte(self.client)
        self._activer("tempo")
        with patch(
            "core.api_widget.importlib.import_module", return_value=self._api_factice(configure=False)
        ):
            reponse = self.client.get("/api/widget/")
        self.assertEqual(reponse.json()["modules"]["tempo"], {"non_configure": True})

    def test_un_module_en_panne_n_arrete_pas_les_autres(self):
        connecte(self.client)
        self._activer("tempo", "clim")

        def en_panne(api):
            raise RuntimeError("secret interne")

        from core import api_widget

        lecteurs = {"tempo": en_panne, "clim": lambda api: {"unites": []}}
        with patch.dict(api_widget.LECTEURS, lecteurs), patch(
            "core.api_widget.importlib.import_module", return_value=self._api_factice()
        ):
            reponse = self.client.get("/api/widget/")
        modules = reponse.json()["modules"]
        self.assertEqual(modules["clim"], {"unites": []})
        self.assertEqual(modules["tempo"], {"erreur": "Données indisponibles"})
        self.assertNotIn("secret interne", reponse.content.decode())

    def test_un_module_inconnu_est_ignore(self):
        connecte(self.client)
        self._activer("exemple")
        self.assertEqual(self.client.get("/api/widget/").json()["modules"], {})

    def test_courbe_de_production_vient_de_la_liaison_d_homotic(self):
        from datetime import datetime
        from types import SimpleNamespace

        from core import api_widget

        instant = datetime(2026, 12, 26, 14, 0)
        info = SimpleNamespace(production_reelle=lambda: [(instant, 1.5)])
        cloud = SimpleNamespace(
            cloud_configured=lambda: True,
            get_consumption_curve_cached=lambda: ([{"end_at": 1, "kw": 2.0}], None, ""),
            get_production_curve_cached=lambda: ([{"end_at": 5, "kw": 0.5}], None, ""),
        )
        modules = {
            "modules.enphase.fonctions": SimpleNamespace(info=info, cloud=cloud),
        }
        with patch.dict("sys.modules", modules):
            courbes = api_widget._courbes_enphase()
        self.assertEqual(courbes["production"], [{"t": instant, "kw": 1.5}])
        self.assertEqual(courbes["consommation"], [{"t": 1, "kw": 2.0}])

    def test_lecteur_enphase_calcule_l_autonomie(self):
        from types import SimpleNamespace

        from core import api_widget

        mesures = {
            "production_w": 2000.0, "consumption_w": 1000.0, "grid_import_w": 0.0,
            "grid_export_w": 1000.0, "solar_to_house_w": 1000.0, "production_wh_today": 5.0,
            "consumption_wh_today": 4.0, "import_wh_today": 1.0, "export_wh_today": 2.0,
        }
        api = SimpleNamespace(get_energy_cached=lambda: (mesures, None, ""))
        resultat = api_widget._enphase(api)
        self.assertEqual(resultat["autonomie_pct"], 100)
        self.assertEqual(resultat["autonomie_jour_pct"], 75)
        self.assertEqual(resultat["production_w"], 2000.0)

    def test_lecteur_enphase_sans_donnees(self):
        from types import SimpleNamespace

        from core import api_widget

        api = SimpleNamespace(get_energy_cached=lambda: (None, None, "Envoy injoignable"))
        self.assertEqual(api_widget._enphase(api), {"erreur": "Envoy injoignable"})

    def test_lecteur_clim_traduit_les_modes(self):
        from types import SimpleNamespace

        from core import api_widget

        unites = [{"label": "Salon", "on": True, "mode": "cool", "temperature": 24, "room_temperature": 26}]
        api = SimpleNamespace(
            get_units_cached=lambda: (unites, None, ""),
            MODE_OPTIONS=[("cool", "Froid")],
            FAN_OPTIONS=["auto"],
            SWING_OPTIONS=["stop"],
            TEMP_MIN=16,
            TEMP_MAX=32,
        )
        resultat = api_widget._clim(api)
        self.assertEqual(resultat["unites"][0]["mode"], "cool")
        self.assertTrue(resultat["unites"][0]["marche"])
        self.assertEqual(resultat["options"]["temperature_min"], 16)
        self.assertEqual(resultat["options"]["modes"][0], {"code": "cool", "libelle": "Froid"})

    def test_lecteur_heure_demarrage_sans_calcul_ne_plante_pas(self):
        from core import api_widget

        resultat = api_widget._heure_demarrage(None)
        self.assertIsNone(resultat["chauffe_eau"]["heure"])
        self.assertTrue(resultat["machines"]["jamais_calcule"])
        self.assertEqual(resultat["machines"]["appareils"], [])

    def test_lecteur_tuya_donne_capteurs_et_prises(self):
        from types import SimpleNamespace

        from core import api_widget

        api = SimpleNamespace(
            get_sensors_cached=lambda: ([{"name": "Salon", "online": True, "temperature": 21.5, "humidity": 50}], None, ""),
            get_plugs_cached=lambda: ([{"id": "p1", "name": "Lave-linge", "online": True, "switch_code": "switch_1", "state": 1}], None, ""),
        )
        resultat = api_widget._tuya(api)
        self.assertEqual(resultat["capteurs"][0]["nom"], "Salon")
        self.assertEqual(resultat["prises"], [{"id": "p1", "nom": "Lave-linge", "en_ligne": True, "code": "switch_1", "etat": True}])

    def test_une_partie_facultative_en_panne_ne_fait_pas_perdre_le_module(self):
        from types import SimpleNamespace

        from core import api_widget

        api = SimpleNamespace(
            get_sensors_cached=lambda: ([], None, ""),
            get_plugs_cached=lambda: (_ for _ in ()).throw(RuntimeError("tuya")),
        )
        resultat = api_widget._tuya(api)
        self.assertEqual(resultat["prises"], [])
        self.assertEqual(resultat["capteurs"], [])

    def test_lecteur_solcast_resume_la_prevision(self):
        from datetime import datetime
        from types import SimpleNamespace

        from core import api_widget

        resume = {"today_kwh": 16.8, "tomorrow_kwh": 9.3, "periods": [{"time": datetime(2026, 12, 26, 12), "pv_kw": 2.5}]}
        resultat = api_widget._solcast(SimpleNamespace(get_summary=lambda: resume))
        self.assertEqual(resultat["aujourdhui_kwh"], 16.8)
        self.assertEqual(resultat["prevision"][0]["kw"], 2.5)

    def test_lecteur_arlo_donne_les_modes(self):
        from types import SimpleNamespace

        from core import api_widget

        etat = {
            "code": "armHome",
            "modes_possibles": [{"code": "armHome", "libelle": "En présence"}],
            "cameras": [{"nom": "Entrée", "batterie": 80, "signal": 3, "image": "https://exemple/i.jpg"}],
        }
        api = SimpleNamespace(etat_cached=lambda: (etat, None, ""), MODES={"armHome": "En présence"})
        resultat = api_widget._arlo(api)
        self.assertEqual(resultat["code_mode"], "armHome")
        self.assertEqual(resultat["modes"][0]["libelle"], "En présence")
        self.assertEqual(resultat["cameras"][0]["image"], "https://exemple/i.jpg")
