# ESPAltherma (fork)

Firmware PlatformIO/Arduino qui lit le port X10A d'une pompe à chaleur Daikin et publie ses valeurs sur MQTT pour Home Assistant. Configuré pour l'installation réelle du propriétaire.

## Commandes

- `pio run -e m5stickcplus` ; tests de décodage sans matériel : `pio test -e native -v` (fournir une trame brute, comparer la chaîne produite).
- OTA : décommenter `upload_port = ESPAltherma.local` dans `platformio.ini`.

## Code

- Configuration dans `src/setup.h`, remplacé par `src/my_setup.h` (gitignoré) s'il existe. `setup.h` est suivi par git avec des identifiants en clair : ne pas y ajouter de secret, relire ce qu'on committe.
- Un seul fichier `include/def/` décommenté. Pour cette machine : `def/French/Altherma(EPRA D_D7 ETV16-ETB16-ETVZ16 E_E7 series 14-18kW).h`, protocole I.
- L'ordre des `#include` de `main.cpp` est significatif : tout est en headers avec des globales.
- Jamais de `delay()` long : `waitLoop` / `extraLoop` continuent à servir MQTT et OTA.
- `converters.h` reprend les conversions de Daikin DChecker : les modifier casse les fichiers `def/`.
- Nouvelle option : macro commentée dans `setup.h` + blocs `#ifdef`.
- Lire `doc/Daikin I protocol.md` avant de toucher à `comm.h`. `contrib/hp_emulator.py` simule une PAC sur port série.

## Machine

- Daikin Altherma 3 H HT N 18 kW monophasée, R32 : extérieur `EPRA18DV3`, intérieur `ETVZ16S23D6V` (bizone native, sans kit EKMIK), ECS 230 L, 160 m², thermostat Madoka.
- Zone principale : plancher, via la vanne mélangeuse M1S, départ R7T. Zone additionnelle : radiateurs, directe, départ R2T. Un seul retour instrumenté, commun : R1T. Aucune sonde de retour par zone.
- Les noms de sondes des fichiers `def/` viennent de DChecker et ne correspondent pas à ceux du guide (R1T et R4T notamment).

## Registres (balayage complet fait, rien d'autre à découvrir)

- Répondent : `0x00 0x10 0x11 0x20 0x21 0x30 0x60 0x61 0x62 0x63 0x64 0x65 0xA0 0xA1`. Laisser `SCAN_ALL_REGISTRIES` commenté : +3 min au démarrage.
- `0x00` ne renvoie que 10 octets : ne pas activer les labels des offsets 10 à 12, lus hors trame.
- `0x63` offsets 8/10/11/12 et `0x62,8` bits 305-307/336 : convid non gérés, ne pas les activer.
- Départ plancher = `0x64,10`, transmis par pas de 2,56 °C tronqués vers le bas. C'est la machine, pas `converters.h` : ne pas « corriger ».
- `0x65,2` suit la sortie d'eau de l'échangeur. Non publiés, donc toujours à 0 : position de M1S, `0x65,4/6`, `0x63,8` et les bits « Mélange vanne » de `0x62`. Le taux d'ouverture n'est pas calculable.
- `0x64,14` (12) = ΔT secondaire ; `0x64,15` (3) = ΔT de refroidissement ; le ΔT primaire (5) n'est pas exposé.
- Consignes : `0x60,9` plancher, `0x62,3` radiateurs, décalage de zone compris. La PAC produit à la plus haute et M1S redescend l'eau du plancher.

## Réglages et mesures de référence

- Lois d'eau : plancher 35 °C à −10 °C → 25 °C à +20 °C ; radiateurs 60 °C → 30 °C. Réglages en vigueur et décalages : `.claude/skills/analyse-pac/reglages.json`.
- ΔT mesuré côté PAC de 2-3 K normal : les pompes de zone imposent le débit.
- Valider toute hypothèse sur le plancher avec les Shelly de Home Assistant : `sensor.temperature_depart_sol_temperature`, `sensor.temperature_retour_sol_temperature`.
