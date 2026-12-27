# Copyright (c) 2026 Romain Guillon
#
# Distribué sous licence MIT. Vous pouvez utiliser, modifier et
# redistribuer ce fichier, y compris commercialement, à condition de
# conserver la présente mention de copyright.
# Voir le fichier LICENSE à la racine du dépôt.

"""Script jetable (à ne pas commiter) : exporte l'historique de la prise
« Raspberry » depuis le cloud Tuya, pour bâtir le profil du lave-vaisselle.

À lancer sur la VM, sous le compte homotic, dans un shell Django :
    manage.py shell < export_prise_tuya.py

Écrit raspberry_logs.csv à la racine du projet (visible sous Y:\\).
Plafonné à MAX_APPELS appels API : le quota Tuya reste intact.
"""

import csv
from datetime import datetime
from pathlib import Path

from django.conf import settings

from modules.tuya.fonctions import api

NOM_PRISE = "raspberry"
DEPUIS = datetime(2026, 10, 7, 0, 0)          # branchée mercredi sur le lave-vaisselle
CODES = "cur_power,add_ele,cur_current,switch_1"
MAX_APPELS = 80
SORTIE = Path(settings.BASE_DIR) / "raspberry_logs.csv"

appels = 0


def get(client, path, query):
    global appels
    if appels >= MAX_APPELS:
        raise SystemExit(f"Plafond de {MAX_APPELS} appels atteint, export partiel.")
    appels += 1
    rep = client._get(path, query)
    if not rep.get("success", False):
        raise RuntimeError(f"{path} : {rep.get('code')} {rep.get('msg')}")
    return rep["result"]


client = api._make_client()
appareils = api._device_list(client._get("/v2.0/cloud/thing/device", "page_size=20"))
appels += 1
prise = next(
    (d for d in appareils if NOM_PRISE in str(d.get("name") or d.get("customName") or "").lower()),
    None,
)
if prise is None:
    noms = [d.get("name") or d.get("customName") for d in appareils]
    raise SystemExit(f"Prise « {NOM_PRISE} » introuvable. Appareils : {noms}")
dev_id = prise["id"]
print(f"Prise trouvée : {prise.get('name')} ({dev_id})")

debut = int(DEPUIS.timestamp() * 1000)
fin = int(datetime.now().timestamp() * 1000)
lignes = []

# API v2 « report-logs » (100 points par page), repli sur la v1 « logs ».
try:
    cle = ""
    while True:
        query = f"codes={CODES}&end_time={fin}" + (f"&last_row_key={cle}" if cle else "") \
            + f"&size=100&start_time={debut}"
        res = get(client, f"/v2.0/cloud/thing/{dev_id}/report-logs", query)
        for log in res.get("logs") or []:
            lignes.append((int(log["event_time"]), log["code"], log["value"]))
        cle = res.get("last_row_key") or ""
        if not res.get("has_more") or not cle:
            break
    source = "v2 report-logs"
except RuntimeError as exc:
    print(f"v2 refusée ({exc}), essai v1")
    lignes, cle = [], ""
    while True:
        query = f"codes={CODES}&end_time={fin}&size=100" + (
            f"&start_row_key={cle}" if cle else "") + f"&start_time={debut}&type=7"
        res = get(client, f"/v1.0/devices/{dev_id}/logs", query)
        for log in res.get("logs") or []:
            lignes.append((int(log["event_time"]), log["code"], log["value"]))
        cle = res.get("next_row_key") or ""
        if not res.get("has_next") or not cle:
            break
    source = "v1 logs"

lignes.sort()
with open(SORTIE, "w", newline="", encoding="utf-8") as f:
    w = csv.writer(f, delimiter=";")
    w.writerow(["heure_locale", "code", "valeur"])
    for ms, code, valeur in lignes:
        w.writerow([datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%S"), code, valeur])

print(f"{len(lignes)} points ({source}), {appels} appels API -> {SORTIE}")
