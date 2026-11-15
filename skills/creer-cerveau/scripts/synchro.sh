#!/usr/bin/env bash
# Synchronise un cerveau avec son dépôt git : sauvegarde locale, récupération, envoi.
# Usage : synchro.sh <dossier du cerveau> [nom de l'agent]
# Sorties : 0 « synchro ok », 2 conflit (rien n'est envoyé, rien n'est perdu), 3 envoi impossible,
#           4 fichiers non modifiables par ce compte (rien n'est tenté).
set -u
dir="${1:?usage: synchro.sh <dossier du cerveau> [nom]}"
nom="${2:-agent}"
cd "$dir" || { echo "dossier introuvable : $dir"; exit 1; }
quand() { date '+%Y-%m-%d %H:%M'; }

# Une seule synchro à la fois (si flock existe).
if command -v flock >/dev/null 2>&1; then
  exec 9>"${TMPDIR:-/tmp}/cerveau-synchro.lock"
  flock -n 9 || { echo "synchro déjà en cours"; exit 0; }
fi

# Plusieurs comptes écrivent dans le même cerveau (ex. un agent et la tâche de synchro) :
# si git ne peut pas remplacer un fichier, il s'arrête à mi-chemin. On le voit avant de commencer.
if find . -maxdepth 0 -writable >/dev/null 2>&1; then
  bloque=$(find . -path ./.git -prune -o \( -type f -o -type d \) ! -writable -print 2>/dev/null | head -5)
  if [ -n "$bloque" ]; then
    echo "$(quand) fichiers non modifiables par $(id -un), rien tenté (donner les droits, ex. ACL) :"
    echo "$bloque"
    exit 4
  fi
fi

if [ -n "$(git status --porcelain)" ]; then
  git add -A && git commit -qm "$nom : sauvegarde $(quand)"
fi

if ! git pull --rebase -q; then
  if [ -d .git/rebase-merge ] || [ -d .git/rebase-apply ]; then
    git rebase --abort
  else
    # Le rebase n'a pas démarré (« could not detach HEAD ») mais git a déjà remplacé une partie
    # des fichiers par la version du dépôt distant. Sans réparation, la sauvegarde suivante
    # enregistrerait ces fichiers comme des retours en arrière (lignes du journal effacées).
    # On remet la version locale de chaque fichier identique à la version distante, et seulement eux :
    # un fichier modifié entre-temps par un agent est différent des deux et reste intact.
    amont=$(git rev-parse -q --verify '@{u}' 2>/dev/null)
    if [ -n "$amont" ]; then
      git diff --name-only -z HEAD | while IFS= read -r -d '' f; do
        if [ -e "$f" ]; then
          distant=$(git rev-parse -q --verify "$amont:$f" 2>/dev/null) || continue
          [ "$(git hash-object -- "$f")" = "$distant" ] && git checkout -q HEAD -- "$f"
        elif ! git cat-file -e "$amont:$f" 2>/dev/null; then
          git checkout -q HEAD -- "$f"
        fi
      done
      git ls-files --others --exclude-standard -z | while IFS= read -r -d '' f; do
        distant=$(git rev-parse -q --verify "$amont:$f" 2>/dev/null) || continue
        [ "$(git hash-object -- "$f")" = "$distant" ] && rm -f -- "$f"
      done
    fi
  fi
  echo "$(quand) conflit avec le dépôt : rien envoyé, les changements locaux restent sauvegardés ici. À régler par l'utilisateur."
  exit 2
fi

git push -q || { echo "$(quand) envoi impossible (réseau ou droits)"; exit 3; }
echo "synchro ok"
