#!/usr/bin/env python3
"""Rattraper : retrouver les conversations (Claude Code, Codex) jamais sauvées dans le cerveau.

Un modèle local (Ollama) lit chaque conversation et note son projet, un résumé, ce qu'il faut
retenir et les idées. L'IA de la session ne lit ensuite que ces notes courtes et les range dans
les fiches. Sans Ollama, les dialogues sont préparés pour qu'un petit modèle (Haiku, Luna) les lise.

Usage :
  rattraper.py trier [--depuis AAAA-MM-JJ] [--max N]   lit les conversations pas encore triées
  rattraper.py trier --auto --fichier <conversation>   appelé en fin de session : tri local seulement
  rattraper.py rapport                                 notes à ranger (JSON), à donner à l'IA
  rattraper.py consolider                              2e passage local : par note, seulement le durable et le nouveau
  rattraper.py marquer [id ...]                        marque comme rangées (toutes si aucun id)
  rattraper.py etat [--reactiver]                      combien à ranger ; --reactiver relance le tri local

Réglages (variables d'environnement, facultatives) :
  CERVEAU                       chemin du cerveau (sinon lu dans les règles globales)
  CERVEAU_RATTRAPAGE_MODELE     modèle Ollama (défaut gemma4:12b)
  OLLAMA_HOST                   adresse d'Ollama (défaut http://127.0.0.1:11434)
  LOURD                         file d'attente partagée de la carte graphique (skill `lourd`, si présent :
                                défaut ~/.agents/skills/lourd/scripts/lourd.py). Le tri local y fait la
                                queue ; en fin de session, si la carte est occupée, il est remis à plus tard.
"""
import contextlib
import importlib.util
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rever import cerveau, extraire  # noqa: E402

HOME = Path.home()
ETAT = HOME / ".agents" / "reves" / "rattrapage.json"
PREPARES = HOME / ".agents" / "reves" / "rattrapage"
MODELE = os.environ.get("CERVEAU_RATTRAPAGE_MODELE", "gemma4:12b")
_hote = urllib.parse.urlsplit(("" if "://" in os.environ.get("OLLAMA_HOST", "") else "http://")
                               + (os.environ.get("OLLAMA_HOST") or "127.0.0.1"))
OLLAMA = f"{_hote.scheme}://{(_hote.hostname or '127.0.0.1').replace('0.0.0.0', '127.0.0.1')}:{_hote.port or 11434}"
MORCEAU = 30_000         # caractères de dialogue lus par le modèle local en une fois
MINIMUM = 1_500          # en dessous, rien à retenir
RECENT = 20 * 60         # une conversation modifiée il y a moins de 20 min est peut-être encore ouverte
INTERNES = ("Mode rêve", "Mode rattrapage", "Tu ranges la mémoire")
LENT = 180               # secondes : au-delà, pour un morceau, la machine est trop lente pour le tri local
LENT_MARQUE = ETAT.with_name("rattrapage.lent")


def lire_etat():
    try:
        return json.loads(ETAT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def ecrire_etat(etat):
    ETAT.parent.mkdir(parents=True, exist_ok=True)
    tmp = ETAT.with_suffix(".tmp")
    tmp.write_text(json.dumps(etat, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(ETAT)


def conversations(depuis):
    """(ia, fichier) des conversations modifiées depuis la date, hors celles encore ouvertes."""
    limite = time.time() - RECENT
    lots = [("claude", (HOME / ".claude" / "projects").glob("*/*.jsonl")),
            ("codex", (HOME / ".codex" / "sessions").glob("**/rollout-*.jsonl"))]
    for ia, fichiers in lots:
        for f in fichiers:
            try:
                m = f.stat().st_mtime
            except OSError:
                continue
            if depuis <= m <= limite:
                yield m, ia, f


def dossier(f):
    """Le dossier où la conversation a été tenue."""
    try:
        with open(f, encoding="utf-8", errors="replace") as h:
            for _, brut in zip(range(40), h):
                try:
                    d = json.loads(brut)
                except ValueError:
                    continue
                c = d.get("cwd") or (d.get("payload") or {}).get("cwd")
                if c:
                    return c
    except OSError:
        pass
    return ""


def dialogue(f):
    return extraire(f, maximum=None)


def carte(brain):
    """Les notes où ranger : chaque fiche de projet, plus les notes qu'une fiche cite ([[projets/…]]),
    avec leur titre. Le reste du projet est du détail : la fiche suffit pour choisir."""
    fiches = sorted((brain / "projets").glob("*/fiche.md"))
    citees = set()
    for fiche in fiches:
        try:
            citees |= set(re.findall(r"\[\[(projets/[^\]|#]+)", fiche.read_text(encoding="utf-8")))
        except OSError:
            pass
    notes = fiches + sorted(brain / f"{c}.md" for c in citees if not c.endswith("/fiche") and (brain / f"{c}.md").exists())
    lignes = []
    for note in sorted(set(notes)):
        rel = note.relative_to(brain).as_posix()
        try:
            texte = note.read_text(encoding="utf-8")
        except OSError:
            continue
        titre = next((l[2:].strip() for l in texte.splitlines() if l.startswith("# ")), note.stem)
        corps = re.sub(r"^---.*?---", "", texte, flags=re.S)
        intro = next((l.strip() for l in corps.splitlines() if l.strip() and not l.startswith(("#", "📂", "|", "-"))), "")
        lignes.append(f"- {rel} : {titre}. {intro[:160]}")
    lignes.append("- notes/a-faire.md : choses à faire qui n'appartiennent à aucun projet")
    lignes.append("- a-trier : rien ne colle, ou conversation sans rien d'utile à garder")
    return "\n".join(lignes)


def demander(consigne):
    corps = json.dumps({"model": MODELE, "prompt": consigne, "stream": False,
                        "options": {"num_ctx": 16384, "temperature": 0.2}}).encode()
    req = urllib.request.Request(f"{OLLAMA}/api/generate", corps, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=900) as r:
        rep = json.load(r).get("response", "")
    m = re.search(r"\{.*\}", rep, re.S)
    return json.loads(m.group(0)) if m else {"projet": "a-trier", "resume": rep[:500]}


def ollama_pret():
    try:
        with urllib.request.urlopen(f"{OLLAMA}/api/tags", timeout=5) as r:
            noms = [m.get("name", "") for m in json.load(r).get("models", [])]
        return any(n == MODELE or n.split(":")[0] == MODELE for n in noms)
    except Exception:
        return False


def verrou():
    """Un seul tri à la fois (fin de session et demande manuelle peuvent se croiser)."""
    v = ETAT.with_name("rattrapage.verrou")
    v.parent.mkdir(parents=True, exist_ok=True)
    try:
        if time.time() - v.stat().st_mtime > 3 * 3600:
            v.unlink()  # verrou d'un tri planté
    except OSError:
        pass
    try:
        os.close(os.open(v, os.O_CREAT | os.O_EXCL))
        return v
    except OSError:
        return None


@contextlib.contextmanager
def place_gpu(quoi, attente):
    """Fait la queue dans la file `lourd` si elle existe sur ce poste (sinon ne fait rien).
    Donne True si on a la place (ou s'il n'y a pas de file), False si elle est restée occupée."""
    chemin = Path(os.environ.get("LOURD") or HOME / ".agents" / "skills" / "lourd" / "scripts" / "lourd.py")
    if not chemin.exists():
        yield True
        return
    try:
        spec = importlib.util.spec_from_file_location("lourd", chemin)
        lourd = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(lourd)
        info = lourd.obtenir("gemma", quoi, attente)
    except Exception as e:  # une file cassée ne doit pas bloquer le tri
        print(f"file lourd ignorée ({e})", file=sys.stderr)
        yield True
        return
    if not info:
        yield False
        return
    stop = threading.Event()

    def pouls():
        while not stop.wait(lourd.POULS):
            d = lourd.lire(lourd.VERROU)
            if d and d.get("jeton") == info["jeton"]:
                d["pouls"] = time.time()
                lourd.ecrire(lourd.VERROU, d)

    threading.Thread(target=pouls, daemon=True).start()
    try:
        yield True
    finally:
        stop.set()
        lourd.rendre_verrou(jeton=info["jeton"])


def trier(depuis, maximum, auto=False, fichier=None):
    brain = cerveau()
    if not brain:
        sys.exit("cerveau introuvable (variable CERVEAU, ou section ## Cerveau des règles globales)")
    lent = LENT_MARQUE.exists()
    local = not lent and ollama_pret()
    if auto and not local:
        return  # en fin de session, on ne trie qu'en local (gratuit) ; sinon rien
    v = verrou()
    if not v:
        print("un tri est déjà en cours", file=sys.stderr)
        return
    try:
        if not local:
            _trier(brain, depuis, maximum, local, lent, fichier)
        else:
            # fin de session : on ne fait pas la queue, la conversation sera triée au prochain passage
            with place_gpu("tri des conversations", 0 if auto else 2 * 3600) as ok:
                if ok:
                    _trier(brain, depuis, maximum, local, lent, fichier)
                else:
                    print("carte graphique occupée : tri remis à plus tard", file=sys.stderr)
    finally:
        v.unlink(missing_ok=True)
        ETAT.with_name("rattrapage.avancement").unlink(missing_ok=True)


def _trier(brain, depuis, maximum, local, lent, fichier):
    if not local:
        print(("Machine trop lente pour le tri local (voir « etat »)" if lent else
               f"Ollama ou le modèle {MODELE} est absent") +
              " : dialogues préparés pour un petit modèle, sans tri local.", file=sys.stderr)
    etat, faits = lire_etat(), 0
    plan = carte(brain)
    liste = sorted(conversations(depuis), key=lambda x: x[0])
    if fichier and Path(fichier).exists() and all(str(f) != str(fichier) for _, _, f in liste):
        ia = "codex" if ".codex" in str(fichier) else "claude"
        liste.append((Path(fichier).stat().st_mtime, ia, Path(fichier)))  # la session qui vient de finir
    avance = ETAT.with_name("rattrapage.avancement")
    debut = datetime.now().strftime("%H:%M")
    for rang, (m, ia, f) in enumerate(liste, 1):
        if maximum and faits >= maximum:
            break
        avance.write_text(f"tri en cours depuis {debut} : conversation {rang} sur {len(liste)} à examiner "
                          f"(celle du {datetime.fromtimestamp(m):%d/%m %H:%M}), {faits} triée(s) ce passage",
                          encoding="utf-8")
        cle = str(f)
        texte = dialogue(f)
        if len(texte) < MINIMUM or texte.split(" : ", 1)[-1].startswith(INTERNES):
            continue
        ancien = etat.get(cle, {})
        if ancien.get("taille") == len(texte):
            continue  # déjà vue dans cet état
        dejala = ancien.get("lu", 0) if ancien.get("statut") == "range" else 0  # ne relire que la suite
        nouveau = texte[dejala:] if dejala < len(texte) else texte
        entree = {"id": f.stem[-8:], "ia": ia, "date": datetime.fromtimestamp(m).strftime("%Y-%m-%d %H:%M"),
                  "dossier": dossier(f), "taille": len(texte), "lu": len(texte), "statut": "trie"}
        if local:
            notes = []
            for i in range(0, len(nouveau), MORCEAU):
                morceau = nouveau[i:i + MORCEAU]
                print(f"{entree['date']} {ia} {entree['id']} : morceau {i // MORCEAU + 1}"
                      f"/{(len(nouveau) - 1) // MORCEAU + 1}", file=sys.stderr, flush=True)
                debut = time.time()
                notes.append(demander(consigne_tri(plan, entree, morceau)))
                if time.time() - debut > LENT:
                    LENT_MARQUE.write_text(f"{datetime.now():%Y-%m-%d %H:%M} : {time.time() - debut:.0f} s pour un morceau",
                                           encoding="utf-8")
                    print(f"Un morceau a pris plus de {LENT // 60} minutes : cette machine est trop lente pour le tri "
                          "local. Il est coupé (rattraper.py etat pour le réactiver) ; l'IA lira les dialogues à la place.",
                          file=sys.stderr)
                    return
            entree["notes"] = notes
        else:
            PREPARES.mkdir(parents=True, exist_ok=True)
            p = PREPARES / f"{entree['id']}.md"
            p.write_text(nouveau, encoding="utf-8")
            entree["dialogue"] = str(p)
        etat[cle] = entree
        ecrire_etat(etat)  # à chaque conversation : on peut interrompre et reprendre
        faits += 1
    print(f"{faits} conversation(s) triée(s). Suite : rattraper.py rapport", file=sys.stderr)


def consigne_tri(plan, entree, morceau):
    return f"""Tu ranges la mémoire d'un utilisateur. Voici les notes de son cerveau où l'on peut ranger quelque chose :

{plan}

Voici une conversation entre lui et une IA, tenue le {entree['date']} dans le dossier `{entree['dossier']}`.
Le dossier aide, mais range selon le SUJET : une conversation lancée dans un dossier peut parler d'un autre projet.
Réponds en français, en JSON seulement :
{{"projet": "<chemin exact d'une note de la liste ci-dessus, ou a-trier>",
  "confiance": "haute|moyenne|basse",
  "resume": "<3 à 5 phrases : de quoi ça parle, ce qui a été trouvé, fait ou décidé>",
  "a_retenir": ["<faits, décisions avec leur raison, états, prochaines étapes, sans rien inventer>"],
  "idees": ["<chaque idée, piste ou sujet proposé, même non retenu, avec un mot sur pourquoi>"]}}
Si la conversation n'a rien d'utile à garder (un essai, une question sans suite), mets "projet": "a-trier" et des listes vides.

Conversation :
{morceau}"""


def consolider():
    """Deuxième passage local : pour chaque note visée, ne garder que le durable et le nouveau.
    Écrit le résultat dans rattrapage-consolide.json et l'affiche (bien plus court que le rapport)."""
    brain = cerveau()
    if not ollama_pret():
        sys.exit("consolider demande le modèle local ; sans lui, utilise « rapport »")
    par_note = {}
    for e in sorted((e for e in lire_etat().values() if e.get("statut") == "trie"), key=lambda e: e["date"]):
        for n in e.get("notes", []):
            cible = (n.get("projet") or "a-trier").strip()
            lignes = [f"[{e['date'][:10]}] " + x for k in ("a_retenir", "idees") for x in (n.get(k) or []) if x]
            if lignes:
                par_note.setdefault(cible, []).extend(lignes)
    with place_gpu("consolidation des notes", 2 * 3600) as ok:
        if not ok:
            sys.exit("carte graphique occupée trop longtemps : relance « consolider » plus tard")
        resultat = _consolider(brain, par_note)
    sortie = ETAT.with_name("rattrapage-consolide.json")
    sortie.write_text(json.dumps(resultat, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(resultat, ensure_ascii=False, indent=1))


def _consolider(brain, par_note):
    resultat = {}
    for cible, lignes in par_note.items():
        if cible == "a-trier":
            resultat[cible] = {"a_trier": lignes}
            continue
        try:
            actuelle = (brain / cible).read_text(encoding="utf-8")
        except OSError:
            actuelle = ""
        paquets, courant = [], []
        for l in lignes:
            if sum(len(x) for x in courant) + len(l) > MORCEAU - len(actuelle) // 2:
                paquets.append(courant)
                courant = []
            courant.append(l)
        paquets.append(courant)
        garde = {"regles_et_decisions": [], "idees": [], "a_faire": []}
        for i, p in enumerate(paquets, 1):
            print(f"{cible} : paquet {i}/{len(paquets)}", file=sys.stderr, flush=True)
            r = demander(consigne_consolider(cible, actuelle[:12000], p))
            for k in garde:
                garde[k] += [x for x in (r.get(k) or []) if isinstance(x, str) and x.strip()]
        resultat[cible] = garde
    return resultat


def consigne_consolider(cible, actuelle, lignes):
    liste = "\n".join(f"- {l}" for l in lignes)
    return f"""Tu tiens la note `{cible}` du cerveau (la mémoire) d'un utilisateur. Voici la note telle qu'elle est :

<<<
{actuelle}
>>>

Voici des éléments relevés dans ses anciennes conversations, avec leur date :

{liste}

Ne garde QUE ce qui servira encore dans un mois et que la note ne dit pas déjà :
- règles de travail et décisions durables, avec leur raison si elle est donnée (« toujours… », « on ne fait plus… parce que… ») ;
- idées pas encore réalisées : sujets, séries, formats, améliorations ;
- choses à faire qui ne semblent pas faites.
Jette tout ce qui est ponctuel ou terminé : fichier généré, vidéo rendue, programmée ou publiée, contrôle passé, état d'un jour.
Fusionne les doublons. Phrases courtes, en français, avec la date entre crochets. N'invente rien.
Réponds en JSON seulement : {{"regles_et_decisions": [...], "idees": [...], "a_faire": [...]}}"""


def rapport():
    a_ranger = [e for e in lire_etat().values() if e.get("statut") == "trie"]
    print(json.dumps(sorted(a_ranger, key=lambda e: e["date"]), ensure_ascii=False, indent=1))


def marquer(ids):
    etat = lire_etat()
    n = 0
    for e in etat.values():
        if e.get("statut") == "trie" and (not ids or e["id"] in ids):
            e["statut"], n = "range", n + 1
            e.pop("notes", None)
            if e.get("dialogue"):
                Path(e.pop("dialogue")).unlink(missing_ok=True)
    ecrire_etat(etat)
    print(f"{n} conversation(s) marquée(s) comme rangée(s)")


def compter(reactiver=False):
    if reactiver:
        LENT_MARQUE.unlink(missing_ok=True)
    avance = ETAT.with_name("rattrapage.avancement")
    if avance.exists() and ETAT.with_name("rattrapage.verrou").exists():
        print(avance.read_text(encoding="utf-8"))
    etat = lire_etat()
    n = sum(1 for e in etat.values() if e.get("statut") == "trie")
    print(f"à ranger : {n} conversation(s) triée(s)" + (" → propose de les ranger (geste « rattraper »)" if n else ""))
    print(f"déjà rangées : {sum(1 for e in etat.values() if e.get('statut') == 'range')}")
    if LENT_MARQUE.exists():
        print(f"tri local coupé, machine trop lente ({LENT_MARQUE.read_text(encoding='utf-8')}) ; "
              "« rattraper.py etat --reactiver » pour réessayer")
    else:
        print(f"tri local : {MODELE} ({'prêt' if ollama_pret() else 'absent'})")


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    args = sys.argv[1:]
    action = args[0] if args else ""
    if action == "trier":
        d = args[args.index("--depuis") + 1] if "--depuis" in args else None
        depuis = datetime.strptime(d, "%Y-%m-%d").timestamp() if d else time.time() - 7 * 86400
        n = int(args[args.index("--max") + 1]) if "--max" in args else 0
        f = args[args.index("--fichier") + 1] if "--fichier" in args else None
        trier(depuis, n, auto="--auto" in args, fichier=f)
    elif action == "rapport":
        rapport()
    elif action == "consolider":
        consolider()
    elif action == "marquer":
        marquer(set(args[1:]))
    elif action == "etat":
        compter("--reactiver" in args)
    else:
        print(__doc__)
