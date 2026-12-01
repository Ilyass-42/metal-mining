#!/usr/bin/env python3
"""
Scraping des genres sur Metal Archives, avec vérification des homonymes.

Pour chaque groupe de dataset.json :
1. on cherche le nom sur le site (ajax-band-search) ;
2. on garde les candidats dont le nom ou l'alias est le même ;
3. pour chaque candidat, on lit sa discographie et on compte
   les albums en commun avec dataset.json ;
4. le candidat qui a le plus d'albums en commun gagne.

Si les albums ne permettent pas de choisir (aucun album en commun, ou égalité),
on compare les titres des chansons (page de chaque sortie du candidat) :
- on garde les candidats qui ont au moins MIN_CHANSONS_COMMUNES chansons en commun ;
- le candidat qui a le plus de chansons en commun gagne.

Catégories écrites dans le fichier détaillé :
- resolu           : un candidat a strictement plus d'albums en commun que les autres
- resolu_chansons  : choix fait avec les chansons
- absent           : aucun groupe de ce nom sur le site
- non_resolu       : des candidats, mais pas assez d'albums ni de chansons en commun
- a_verifier       : égalité entre les deux meilleurs candidats (albums, puis chansons)
- erreur           : problème pendant la requête (le groupe est retenté à la reprise)

Fichiers produits :
- --output  : {groupe: genre ou None}, même format qu'avant ;
- --details : une entrée par groupe (catégorie, candidats, albums et chansons en commun).
  La reprise utilise ce fichier : les groupes déjà traités ne sont pas refaits.

Lancement (depuis la racine du dépôt) :
    python data_collection/metallum_webscraper.py -n 1000 --headless
"""

import argparse
import html
import json
import os
import re
import time
import unicodedata
import urllib.parse
from collections import Counter

URL_RECHERCHE = "https://www.metal-archives.com/search/ajax-band-search/?field=name&query="
URL_DISCOGRAPHIE = "https://www.metal-archives.com/band/discography/id/{}/tab/all"

# Comparaison des chansons : en dessous de ce nombre, on considère que c'est le hasard
# (titres comme "Intro" ou "Outro"). Sur nos 1000 groupes, le meilleur score est
# soit 0 ou 1, soit 85 : le seuil 2 sépare ces deux cas.
MIN_CHANSONS_COMMUNES = 2

DEFAULT_TOP_N = 100
DELAY = 1.0


def racine_projet():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def chemin_details_par_defaut(chemin_sortie):
    base, extension = os.path.splitext(chemin_sortie)
    return base + "_details" + extension


def normaliser(texte):
    # minuscules, accents retirés (ÿ -> y), & -> and, puis seulement lettres et chiffres
    texte = unicodedata.normalize("NFKD", texte)
    texte = "".join(caractere for caractere in texte if not unicodedata.combining(caractere))
    texte = texte.lower().replace("&", "and")
    return "".join(caractere for caractere in texte if caractere.isalnum())


def lire_ligne(ligne):
    # ligne = [html du lien, genre, pays]
    lien_html, genre, pays = ligne[0], ligne[1], ligne[2]
    url = re.search(r'href="([^"]+)"', lien_html).group(1)
    nom_site = html.unescape(re.search(r">([^<]+)</a>", lien_html).group(1))
    aka = []
    morceau_aka = re.search(r"a\.k\.a\.</strong>\s*(.*?)\s*\)?\s*<!--", lien_html)
    if morceau_aka:
        texte_aka = html.unescape(morceau_aka.group(1)).rstrip(")")
        aka = [nom.strip() for nom in texte_aka.split(",")]
    identifiant = url.rstrip("/").split("/")[-1]
    return {"nom_site": nom_site, "aka": aka, "genre": genre, "pays": pays, "url": url, "id": identifiant}


def charger_dataset(chemin):
    with open(chemin, encoding="utf-8") as fichier:
        donnees = json.load(fichier)
    if "dataset" in donnees and "dataset" in donnees["dataset"]:
        donnees = donnees["dataset"]["dataset"]
    elif "dataset" in donnees:
        donnees = donnees["dataset"]
    return donnees


def groupes_par_nb_chansons(donnees, nb_groupes):
    # du groupe qui a le plus de chansons au groupe qui en a le moins
    nb_chansons = {
        groupe: sum(len(album.get("songs", [])) for album in info.get("albums", {}).values())
        for groupe, info in donnees.items()
    }
    groupes_tries = sorted(nb_chansons, key=nb_chansons.get, reverse=True)
    return groupes_tries[:nb_groupes]


def chansons_du_groupe(donnees, groupe):
    return {
        normaliser(chanson.get("title", ""))
        for album in donnees[groupe].get("albums", {}).values()
        for chanson in album.get("songs", [])
        if chanson.get("title", "").strip()
    }


# ---------- Lecture du site ----------

def chercher_candidats(groupe, navigateur, delai):
    from selenium.webdriver.common.by import By

    navigateur.get(URL_RECHERCHE + urllib.parse.quote(groupe, safe=""))
    reponse = json.loads(navigateur.find_element(By.TAG_NAME, "body").text)
    time.sleep(delai)

    nom_normalise = normaliser(groupe)
    return [
        candidat for candidat in (lire_ligne(ligne) for ligne in reponse["aaData"])
        if normaliser(candidat["nom_site"]) == nom_normalise
        or nom_normalise in [normaliser(nom) for nom in candidat["aka"]]
    ]


def albums_du_candidat(candidat, navigateur, delai):
    from selenium.webdriver.common.by import By

    navigateur.get(URL_DISCOGRAPHIE.format(candidat["id"]))
    albums_site = set()
    for ligne in navigateur.find_elements(By.CSS_SELECTOR, "table tbody tr"):
        cellules = ligne.find_elements(By.TAG_NAME, "td")
        if cellules:
            albums_site.add(normaliser(cellules[0].text))
    time.sleep(delai)
    return albums_site


def liens_des_sorties(candidat, navigateur, delai):
    # liens vers la page de chaque sortie (album, EP, démo...) du candidat
    from selenium.webdriver.common.by import By

    navigateur.get(URL_DISCOGRAPHIE.format(candidat["id"]))
    liens = []
    for ligne in navigateur.find_elements(By.CSS_SELECTOR, "table tbody tr"):
        for lien in ligne.find_elements(By.CSS_SELECTOR, "td a"):
            adresse = lien.get_attribute("href") or ""
            if "/albums/" in adresse:
                liens.append(adresse)
                break
    time.sleep(delai)
    return liens


def chansons_de_la_sortie(lien, navigateur, delai):
    # titres des chansons sur la page d'une sortie
    from selenium.webdriver.common.by import By

    navigateur.get(lien)
    cellules = navigateur.find_elements(By.CSS_SELECTOR, "table.table_lyrics td.wrapWords")
    time.sleep(delai)
    return {normaliser(cellule.text) for cellule in cellules if cellule.text.strip()}


# ---------- Décisions ----------

def decider_par_albums(candidats):
    # candidats déjà triés : le plus d'albums en commun en premier
    if len(candidats) == 0:
        return "absent", None
    if candidats[0]["nb_albums_communs"] == 0:
        return "non_resolu", None
    if len(candidats) > 1 and candidats[0]["nb_albums_communs"] == candidats[1]["nb_albums_communs"]:
        return "a_verifier", None
    return "resolu", candidats[0]


def decider_par_chansons(candidats):
    # candidats déjà triés : le plus de chansons en commun en premier
    if candidats[0]["nb_chansons_communes"] < MIN_CHANSONS_COMMUNES:
        return "non_resolu", None
    if len(candidats) > 1 and candidats[0]["nb_chansons_communes"] == candidats[1]["nb_chansons_communes"]:
        return "a_verifier", None
    return "resolu_chansons", candidats[0]


def ecrire_decision_chansons(resultat):
    # écrit la décision des chansons dans le résultat, à partir des candidats déjà comptés
    candidats = resultat["candidats"]
    candidats.sort(key=lambda candidat: candidat["nb_chansons_communes"], reverse=True)
    categorie, gagnant = decider_par_chansons(candidats)
    resultat["categorie"] = categorie
    resultat["genre"] = gagnant["genre"] if gagnant else None
    resultat["url"] = gagnant["url"] if gagnant else None
    resultat["nb_chansons_communes"] = gagnant["nb_chansons_communes"] if gagnant else 0
    return resultat


def reappliquer_regle_chansons(resultats):
    # si MIN_CHANSONS_COMMUNES change, les groupes déjà comparés par chansons
    # sont recalculés avec les chiffres déjà enregistrés (aucune requête)
    for info in resultats.values():
        if info.get("etape_chansons_faite"):
            ecrire_decision_chansons(info)
    return resultats


# ---------- Traitement d'un groupe ----------

def comparer_albums(groupe, donnees, navigateur, delai):
    albums_donnees = {normaliser(album) for album in donnees[groupe].get("albums", {})}
    candidats = chercher_candidats(groupe, navigateur, delai)

    for candidat in candidats:
        albums_site = albums_du_candidat(candidat, navigateur, delai)
        candidat["nb_albums_site"] = len(albums_site)
        candidat["albums_communs"] = sorted(albums_donnees & albums_site)
        candidat["nb_albums_communs"] = len(candidat["albums_communs"])

    candidats.sort(key=lambda candidat: candidat["nb_albums_communs"], reverse=True)
    categorie, gagnant = decider_par_albums(candidats)
    return {
        "categorie": categorie,
        "genre": gagnant["genre"] if gagnant else None,
        "url": gagnant["url"] if gagnant else None,
        "nb_albums_communs": gagnant["nb_albums_communs"] if gagnant else 0,
        "nb_albums_donnees": len(albums_donnees),
        "candidats": candidats,
    }


def comparer_chansons(resultat, chansons_donnees, navigateur, delai):
    for candidat in resultat["candidats"]:
        chansons_site = set()
        for lien in liens_des_sorties(candidat, navigateur, delai):
            chansons_site |= chansons_de_la_sortie(lien, navigateur, delai)
        candidat["nb_chansons_site"] = len(chansons_site)
        candidat["chansons_communes"] = sorted(chansons_donnees & chansons_site)
        candidat["nb_chansons_communes"] = len(candidat["chansons_communes"])

    resultat["nb_chansons_donnees"] = len(chansons_donnees)
    resultat["etape_chansons_faite"] = True
    return ecrire_decision_chansons(resultat)


def traiter_groupe(groupe, donnees, navigateur, delai):
    resultat = comparer_albums(groupe, donnees, navigateur, delai)
    # les chansons servent seulement quand les albums n'ont pas permis de choisir
    if resultat["categorie"] in ("non_resolu", "a_verifier"):
        resultat = comparer_chansons(resultat, chansons_du_groupe(donnees, groupe), navigateur, delai)
    return resultat


# ---------- Fichiers ----------

def genres_simples(resultats, groupes):
    # même format que l'ancien script : {groupe: genre ou None}
    return {
        groupe: resultats[groupe].get("genre")
        for groupe in groupes
        if groupe in resultats
    }


def ecrire_json(contenu, chemin):
    dossier = os.path.dirname(chemin)
    if dossier:
        os.makedirs(dossier, exist_ok=True)
    with open(chemin, "w", encoding="utf-8") as fichier:
        json.dump(contenu, fichier, indent=2, ensure_ascii=False)


def sauvegarder(resultats, groupes, chemin_sortie, chemin_details):
    ecrire_json(resultats, chemin_details)
    ecrire_json(genres_simples(resultats, groupes), chemin_sortie)


def charger_reprise(chemin_details):
    # groupes déjà traités ; ceux en erreur sont retentés
    if not os.path.exists(chemin_details):
        return {}
    with open(chemin_details, encoding="utf-8") as fichier:
        resultats = json.load(fichier)
    resultats = {groupe: info for groupe, info in resultats.items() if info["categorie"] != "erreur"}
    return reappliquer_regle_chansons(resultats)


def creer_navigateur(headless):
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options

    options = Options()
    if headless:
        options.add_argument("--headless=new")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
    return webdriver.Chrome(options=options)


def main():
    parser = argparse.ArgumentParser(
        description="Genres Metal Archives, avec vérification des homonymes (albums puis chansons)"
    )
    parser.add_argument("-f", "--filepath", default=None,
                        help="dataset JSON (défaut : data/dataset.json)")
    parser.add_argument("-n", "--top", type=int, default=DEFAULT_TOP_N,
                        help=f"nombre de groupes (les plus gros en nombre de chansons) (défaut : {DEFAULT_TOP_N})")
    parser.add_argument("-o", "--output", default=os.path.join(racine_projet(), "data", "bands_genres.json"),
                        help="sortie simple {groupe: genre ou None}")
    parser.add_argument("--details", default=None,
                        help="sortie détaillée et fichier de reprise (défaut : <output>_details.json)")
    parser.add_argument("-d", "--delay", type=float, default=DELAY,
                        help=f"secondes entre deux requêtes (défaut : {DELAY})")
    parser.add_argument("--sauvegarde_tous_les", type=int, default=50,
                        help="sauvegarde tous les N groupes (défaut : 50)")
    parser.add_argument("--headless", action="store_true", help="navigateur sans fenêtre")
    args = parser.parse_args()

    chemin_dataset = args.filepath or os.path.join(racine_projet(), "data", "dataset.json")
    chemin_details = args.details or chemin_details_par_defaut(args.output)

    print(f"Lecture de {chemin_dataset}...")
    donnees = charger_dataset(chemin_dataset)
    groupes = groupes_par_nb_chansons(donnees, args.top)

    resultats = charger_reprise(chemin_details)
    groupes_a_traiter = [groupe for groupe in groupes if groupe not in resultats]
    print(len(groupes), "groupes,", len(groupes_a_traiter), "à traiter")

    navigateur = creer_navigateur(args.headless)
    try:
        navigateur.get("https://www.metal-archives.com/")
        time.sleep(2)

        for numero, groupe in enumerate(groupes_a_traiter, 1):
            try:
                resultats[groupe] = traiter_groupe(groupe, donnees, navigateur, args.delay)
            except Exception as erreur:
                resultats[groupe] = {"categorie": "erreur", "genre": None, "message": str(erreur)[:200]}

            info = resultats[groupe]
            print(f"[{numero}/{len(groupes_a_traiter)}] {groupe} -> {info['categorie']}",
                  info.get("genre") or "",
                  f"({info.get('nb_albums_communs', 0)} albums, {info.get('nb_chansons_communes', 0)} chansons)")

            if numero % args.sauvegarde_tous_les == 0:
                sauvegarder(resultats, groupes, args.output, chemin_details)
    finally:
        navigateur.quit()
        sauvegarder(resultats, groupes, args.output, chemin_details)

    print(Counter(info["categorie"] for info in resultats.values()))
    print(f"Sortie simple : {args.output}")
    print(f"Sortie détaillée : {chemin_details}")


if __name__ == "__main__":
    main()
