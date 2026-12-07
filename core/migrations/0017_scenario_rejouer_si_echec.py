# Copyright (c) 2026 Romain Guillon
#
# Distribué sous licence MIT. Vous pouvez utiliser, modifier et
# redistribuer ce fichier, y compris commercialement, à condition de
# conserver la présente mention de copyright.
# Voir le fichier LICENSE à la racine du dépôt.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0016_liaison_estimation_chauffe"),
    ]

    operations = [
        migrations.AddField(
            model_name="scenario",
            name="rejouer_si_echec",
            field=models.BooleanField(
                default=False, verbose_name="rejouer en cas d'échec"
            ),
        ),
    ]
