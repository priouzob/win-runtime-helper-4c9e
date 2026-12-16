# Chess Assistant Pro

Assistant d'analyse, Autopilot et gestionnaire de vente Eldorado.gg pour Chess.com (Windows).

## Installation rapide (nouvel utilisateur)

1. **Prérequis** :
   - Windows 10 ou 11
   - [Python 3.11 ou 3.12](https://www.python.org/downloads/) (cocher **"Add Python to PATH"** lors de l'installation)
   - Google Chrome installé

2. **Télécharger le projet** :
   - Via Git : `git clone https://github.com/priouzob/chess-assistant-pro.git`
   - Ou via le bouton **Code → Download ZIP** sur GitHub (puis extraire le dossier).

3. **Lancer le logiciel** :
   - Double-clique sur `Lancer_Chess_Assistant.bat`.
   - Au premier lancement :
     - Les dépendances Python (`requirements.txt`) s'installent automatiquement.
     - Les moteurs (`stockfish.exe`, `lc0.exe`, `onnxruntime.dll`) sont téléchargés automatiquement depuis la dernière Release GitHub dans `bin/`.
     - Tes paramètres (`settings.json`), comptes et profils Chrome restent **strictement locaux** sur ton PC.

## Mise à jour automatique

À chaque lancement, le logiciel vérifie le fichier `VERSION` sur GitHub. Si une nouvelle version est disponible, une fenêtre propose d'installer la mise à jour automatiquement et de redémarrer le logiciel (sans toucher à tes comptes, profils Chrome ou réglages).
