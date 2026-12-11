"""Visuel « CALI PROMO » format écran du groupement Calipharma (800 × 1500 mm, portrait).

Trame fixe (fond rouge à ondes, cadre jaune et logo Calipharma : calipromo/fond.jpg, repris du fichier du graphiste),
dates de l'opération, titre et 1 à 6 produits. Chaque produit : photo détourée, nom, précision, descriptif facultatif,
marque, et soit un prix promo (prix barré facultatif), soit une pastille de remise en € ou en %.
Le dessin est fait en 2000 × 3750 pixels (même géométrie que la maquette web), puis exporté en PNG ou en PDF
800 × 1500 mm.

Polices provisoires (en attendant Zacbel X et Morganite) : Poppins pour les textes, League Gothic pour les prix.
"""
from __future__ import annotations

import io
import math
import re
import unicodedata
from datetime import date
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

ICI = Path(__file__).parent
DOSSIER = ICI / "calipromo"
POLICES = ICI / "polices"
W, H = 2000, 3750
LARGEUR_MM, HAUTEUR_MM = 800, 1500
RED, YEL, INK, WHITE = (229, 37, 33), (248, 233, 40), (29, 29, 27), (255, 255, 255)
SX = 0.8  # compression horizontale des chiffres de prix (police condensée)
MAX_PRODUITS = 6
MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre",
        "décembre"]
TITRE_DEFAUT = "CALI PROMO"
MENTION_PRIX_BARRE = "*Prix le plus bas pratiqué au cours des 30 jours précédant l'offre"
MODES = {"prix": "Prix promo", "remise": "Remise en €", "pct": "Remise en %", "mot": "Mot « PROMO »"}
MOT_PROMO = "PROMO"
# Formats : « écran » (800 × 1500 mm, 1 à 6 produits) et « produit seul » (visuel 4:5 des publications et du rayon,
# 1080 × 1350 en double résolution, un seul produit, comme les visuels Facebook CALIPROMO)
FORMAT_ECRAN, FORMAT_PRODUIT = "ecran", "produit"
FORMATS = {FORMAT_ECRAN: "Écran 800 × 1500 mm (1 à 6 produits)", FORMAT_PRODUIT: "Produit seul (1080 × 1350, rayon et réseaux)"}
WP, HP = 2160, 2700
LARGEUR_MM_P, HAUTEUR_MM_P = 200, 250

_FICHIERS_POLICES = {400: POLICES / "Poppins-Regular.ttf", 600: DOSSIER / "Poppins-SemiBold.ttf",
                     700: POLICES / "Poppins-Bold.ttf", "cond": DOSSIER / "LeagueGothic-Regular.ttf"}


def produit_vide() -> dict:
    return {"cip": "", "nom": "", "sous": "", "marque": "", "mode": "prix", "prix": "", "ref": "", "remise": "",
            "pct": "", "desc": "", "show_desc": False, "detour": True}


EXEMPLE = {
    "debut": date(2026, 11, 1), "fin": date(2026, 11, 30), "titre": TITRE_DEFAUT, "mref": MENTION_PRIX_BARRE,
    "produits": [
        {"nom": "Spray Nasal DM", "sous": "Décongestionnant Bio 15 ml", "marque": "Pranarôm", "photo": "pranarom",
         "mode": "prix", "prix": "5,95", "ref": "8,85", "show_desc": True,
         "desc": "Conçu pour aider à dégager le nez encombré, ce spray nasal à base d'huiles essentielles bio contribue "
                 "à décongestionner, assainir et rafraîchir les voies nasales sans dessécher la muqueuse. Il s'utilise "
                 "en cas de congestion nasale, notamment lors d'un rhume, d'une rhinite ou d'une rhinosinusite."},
        {"nom": "Citrate de Bétaïne UPSA", "sous": "Comprimés effervescents", "marque": "UPSA", "photo": "upsa",
         "mode": "remise", "remise": "1", "show_desc": True,
         "desc": "À prendre en cas de digestion difficile, ce médicament aide à soulager les troubles digestifs comme "
                 "la sensation de lourdeur, les ballonnements ou la digestion lente. Son format effervescent se dissout "
                 "dans un verre d'eau pour une prise simple après les repas."},
        {"nom": "Granions Collagène+ Multi", "sous": "Peau, ongles et cheveux — 60 comprimés", "marque": "Granions",
         "photo": "granions", "mode": "prix", "prix": "13,90", "ref": "23,22", "show_desc": True,
         "desc": "À base de 5 types de collagène, de vitamines et de minéraux, ce complément alimentaire accompagne une "
                 "routine beauté ciblée pour la peau, les ongles et les cheveux. Il contient notamment de la biotine, "
                 "qui contribue au maintien d'une peau et de cheveux normaux."},
        {"nom": "Vicks VapoRub", "sous": "Pommade 50 g", "marque": "Vicks", "photo": "vicks", "mode": "remise",
         "remise": "2", "show_desc": True,
         "desc": "Cette pommade s'utilise en friction ou en inhalation pour aider à soulager les symptômes du rhume, "
                 "comme le nez bouché et la toux liée au refroidissement. Elle s'applique sur la poitrine et/ou le dos, "
                 "ou s'utilise en inhalation selon les recommandations d'utilisation."},
        {"nom": "FortéNuit 8H", "sous": "30 comprimés", "marque": "Forté Pharma", "photo": "fortenuit", "mode": "prix",
         "prix": "11,90", "ref": "15,84", "show_desc": True,
         "desc": "Ce complément alimentaire aide à réduire le temps d'endormissement grâce à la mélatonine. Il associe "
                 "aussi des plantes comme la passiflore, la valériane et le pavot de Californie, ainsi que des vitamines "
                 "B3 et B6, pour accompagner la relaxation et le fonctionnement normal du système nerveux."},
    ]}


def photo_exemple(nom: str) -> Image.Image:
    return Image.open(DOSSIER / "produits" / f"{nom}.webp").convert("RGBA")


# --------------------------------------------------------------------------- polices et textes
@lru_cache(maxsize=256)
def _police(poids, taille: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(_FICHIERS_POLICES[poids]), max(1, int(round(taille))))


def _f(poids, taille):
    return _police(poids, int(round(taille)))


def _largeur(texte, poids, taille) -> float:
    return _f(poids, taille).getlength(texte)


def _ecrire(d: ImageDraw.ImageDraw, x, y, texte, poids, taille, couleur):
    """Texte posé sur sa ligne de base (comme la maquette web)."""
    d.text((x, y), texte, font=_f(poids, taille), fill=couleur, anchor="ls")


def _ajuster(texte, poids, taille, maxi, mini=0.55) -> float:
    t = taille
    while _largeur(texte, poids, t) > maxi and t > taille * mini:
        t -= 1
    return t


def _couper(texte, poids, taille, maxi) -> list[str]:
    lignes = []
    for para in str(texte).split("\n"):
        ligne = ""
        for mot in para.split():
            essai = f"{ligne} {mot}" if ligne else mot
            if _largeur(essai, poids, taille) > maxi and ligne:
                lignes.append(ligne)
                ligne = mot
            else:
                ligne = essai
        if ligne:
            lignes.append(ligne)
    return lignes


def _cond_largeur(texte, hauteur) -> float:
    """Largeur d'un texte en police condensée dont les capitales mesurent environ « hauteur »."""
    return _largeur(texte, "cond", hauteur / 0.74) * SX


def _cond_ecrire(img: Image.Image, x, base, texte, hauteur, couleur):
    """Texte en police condensée, comprimé à 80 % en largeur, posé sur sa ligne de base."""
    police = _f("cond", hauteur / 0.74)
    l, t, r, b = police.getbbox(texte, anchor="ls")
    if r <= l or b <= t:
        return
    marge = 4
    masque = Image.new("L", (r - l + 2 * marge, b - t + 2 * marge), 0)
    ImageDraw.Draw(masque).text((marge - l, marge - t), texte, font=police, fill=255, anchor="ls")
    nl = max(1, round(masque.width * SX))
    masque = masque.resize((nl, masque.height), Image.LANCZOS)
    couche = Image.new("RGBA", masque.size, couleur + (255,))
    img.alpha_composite(_avec_alpha(couche, masque), (int(round(x + (l - marge) * SX)), int(round(base + t - marge))))


def _avec_alpha(couche, masque):
    couche.putalpha(masque)
    return couche


# --------------------------------------------------------------------------- prix
def montant(v):
    """« 5,95 » -> ("5", "95") ; None si illisible."""
    t = re.sub(r"\s|€", "", str(v or "")).replace(".", ",")
    if not t:
        return None
    e, _, c = t.partition(",")
    if not e.isdigit() or (c and not c.isdigit()):
        return None
    return e, (c + "00")[:2]


def _prix_dims(h, m, cr=0.36):
    a = _cond_largeur(m[0], h)
    col = max(_cond_largeur("€", h * 0.42), _cond_largeur(m[1], h * cr))
    return a, col, a + h * 0.05 + col


def _dessiner_prix(img, px, base, h, m, couleur, cr=0.36):
    a, _col, w = _prix_dims(h, m, cr)
    _cond_ecrire(img, px, base, m[0], h, couleur)
    cx = px + a + h * 0.05
    _cond_ecrire(img, cx, base - h + h * 0.42, "€", h * 0.42, couleur)
    _cond_ecrire(img, cx, base, m[1], h * cr, couleur)
    return w


def _largeur_bloc(h, p):
    m = montant(p.get("prix"))
    if not m:
        return 0
    w = _prix_dims(h, m)[2]
    r = montant(p.get("ref"))
    if r:
        w += h * 0.16 + _prix_dims(h * 0.42, r, 0.5)[2] + h * 0.05
    return w


def _dessiner_bloc(img, px, top, h, p):
    m = montant(p.get("prix"))
    if not m:
        return
    w = _dessiner_prix(img, px, top + h, h, m, WHITE)
    r = montant(p.get("ref"))
    if not r:
        return
    hs = h * 0.42
    sx, sb = px + w + h * 0.16, top + hs
    ws = _dessiner_prix(img, sx, sb, hs, r, YEL, 0.5)
    d = ImageDraw.Draw(img)
    _ecrire(d, sx - hs * 0.34, top + hs * 0.38, "*", 700, hs * 0.62, INK)
    d.line([(sx - hs * 0.08, top + hs * 0.05), (sx + ws + hs * 0.08, sb + hs * 0.12)], fill=INK,
           width=max(2, round(h * 0.016)))


def _pastille(img, cx, cy, r, p):
    d = ImageDraw.Draw(img)
    n = 18
    pts = []
    for i in range(n * 2):
        a = -math.pi / 2 + i * math.pi / n
        rr = r * 0.84 if i % 2 else r
        pts.append((cx + math.cos(a) * rr, cy + math.sin(a) * rr))
    d.polygon(pts, fill=YEL)
    pct = p.get("mode") == "pct"
    v = str((p.get("pct") if pct else p.get("remise")) or "").strip().replace(".", ",")
    if not v:
        return
    principal, petit = "–" + v, "%" if pct else "€"
    h = r * 0.92
    a, b = _cond_largeur(principal, h), _cond_largeur(petit, h * 0.45)
    k = min(1, r * 1.45 / (a + b + h * 0.04))
    h, a, b = h * k, a * k, b * k
    x0, base = cx - (a + b + h * 0.04) / 2, cy + h / 2
    _cond_ecrire(img, x0, base, principal, h, RED)
    _cond_ecrire(img, x0 + a + h * 0.04, base - h + h * 0.45, petit, h * 0.45, RED)


# --------------------------------------------------------------------------- photos
def masque_fond_uni(img: Image.Image):
    """Masque (0/1, numpy) de l'objet posé sur un fond uni (blanc le plus souvent) relié aux bords, ou None si le fond
    n'est pas uni. Tolérance serrée, réglée sur le bruit du fond : une boîte blanche (gris 245) sur fond blanc (255)
    reste entière. Miettes retirées, trous bouchés ; un objet presque convexe (boîte, flacon, tube) prend le contour
    de son enveloppe convexe (bords droits, sans dentelure d'ombre)."""
    import cv2
    a = np.array(img.convert("RGBA"))
    rgb = a[..., :3].astype(np.int16)
    h, w = rgb.shape[:2]
    bord = np.concatenate([rgb[0], rgb[-1], rgb[:, 0], rgb[:, -1]])
    vis = np.concatenate([a[0, :, 3], a[-1, :, 3], a[:, 0, 3], a[:, -1, 3]]) > 0
    if vis.mean() < 0.5:
        return None  # photo déjà détourée (bords transparents) : rien à retirer ici
    bord = bord[vis]
    ref = np.median(bord, axis=0)
    ecart = np.abs(bord - ref).max(axis=1)
    if (ecart <= 12).mean() < 0.85:
        return None  # fond non uni : laisser l'IA
    tol = int(min(8, max(3, np.percentile(ecart[ecart <= 12], 95) + 2)))
    fond = (np.abs(rgb - ref).max(axis=2) <= tol) | (a[..., 3] == 0)
    n, lab = cv2.connectedComponents(fond.astype(np.uint8), connectivity=4)
    bords = np.unique(np.concatenate([lab[0], lab[-1], lab[:, 0], lab[:, -1]]))
    objet = (~np.isin(lab, bords[bords > 0])).astype(np.uint8)
    n, lab, st, _ = cv2.connectedComponentsWithStats(objet, connectivity=8)
    if n > 1:
        aires = st[1:, cv2.CC_STAT_AREA]
        garder = np.zeros(n, bool)
        garder[1:] = aires >= max(50, aires.max() * 0.01)
        objet = garder[lab].astype(np.uint8)
    k = max(3, int(max(h, w) * 0.008)) | 1
    noyau = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
    objet = cv2.morphologyEx(objet, cv2.MORPH_CLOSE, noyau)
    objet = cv2.morphologyEx(objet, cv2.MORPH_OPEN, noyau)
    contours, _ = cv2.findContours(objet, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    objet = np.zeros_like(objet)
    cv2.drawContours(objet, contours, -1, 1, thickness=cv2.FILLED)
    if len(contours) == 1:
        env = cv2.convexHull(contours[0])
        if objet.sum() / max(1.0, cv2.contourArea(env)) > 0.93:
            objet = np.zeros_like(objet)
            cv2.fillPoly(objet, [env], 1)
    if not 0.03 < objet.mean() < 0.97:
        return None
    return objet


def appliquer_masque(img: Image.Image, objet) -> Image.Image:
    """Découpe l'image selon le masque (0/1), contour adouci d'un pixel, puis recadre."""
    import cv2
    a = np.array(img.convert("RGBA"))
    alpha = cv2.GaussianBlur((objet * 255).astype(np.uint8), (0, 0), max(0.7, max(a.shape[:2]) / 1500))
    a[..., 3] = np.minimum(a[..., 3], alpha)
    return recadrer(Image.fromarray(a, "RGBA"))


def detourer(img: Image.Image) -> Image.Image:
    """Retire le fond uni relié aux bords de la photo (voir masque_fond_uni) et recadre au plus juste ; photo
    simplement recadrée si le fond n'est pas uni."""
    rgba = img.convert("RGBA")
    rgba.thumbnail((1400, 1400))
    objet = masque_fond_uni(rgba)
    return appliquer_masque(rgba, objet) if objet is not None else recadrer(rgba)


def recadrer(img: Image.Image) -> Image.Image:
    img = img.convert("RGBA")
    boite = img.getchannel("A").point(lambda v: 255 if v > 10 else 0).getbbox()
    return img.crop(boite) if boite else img


def _photo(img: Image.Image, photo, z):
    if photo is None:
        return
    s = min(z[2] / photo.width, z[3] / photo.height)
    w, h = max(1, round(photo.width * s)), max(1, round(photo.height * s))
    p = photo.resize((w, h), Image.LANCZOS)
    x, y = round(z[0] + (z[2] - w) / 2), round(z[1] + (z[3] - h) / 2)
    marge = 60
    ombre = Image.new("RGBA", (w + 2 * marge, h + 2 * marge), (60, 0, 0, 0))
    alpha = Image.new("L", ombre.size, 0)
    alpha.paste(p.getchannel("A").point(lambda v: v * 0.45), (marge, marge))
    ombre.putalpha(alpha.filter(ImageFilter.GaussianBlur(17)))
    img.alpha_composite(ombre, (x - marge + 10, y - marge + 16))
    img.alpha_composite(p, (x, y))


# --------------------------------------------------------------------------- textes d'un produit
def _textes(img, p, tx, ty, tw, bas, k):
    d = ImageDraw.Draw(img)
    y = ty
    nom = p.get("nom", "").strip()
    if nom:
        s = _ajuster(nom, 700, 64 * k, tw, 0.6)
        lignes = _couper(nom, 700, s, tw)[:2] if _largeur(nom, 700, s) > tw else [nom]
        for ligne in lignes:
            y += s * 0.95
            _ecrire(d, tx, y, ligne, 700, s, WHITE)
    sous = p.get("sous", "").strip()
    if sous:
        s = _ajuster(sous, 600, 36 * k, tw, 0.6)
        y += s * 1.25
        _ecrire(d, tx, y, sous, 600, s, WHITE)
    sb = 48 * k
    desc = p.get("desc", "").strip() if p.get("show_desc") else ""
    if desc:
        top = y + 44 * k
        place = bas - sb * 1.7 - top
        s = 29 * k
        while True:
            lignes, lh = _couper(desc, 400, s, tw), s * 1.34
            if len(lignes) * lh <= place or s - 0.5 < 19 * k:
                break
            s -= 0.5
        maxi = max(0, int(place // lh))
        if len(lignes) > maxi:
            lignes = lignes[:maxi]
            if maxi:
                lignes[-1] = re.sub(r"\s*\S*$", "…", lignes[-1])
        for i, ligne in enumerate(lignes):
            _ecrire(d, tx, top + s + i * lh, ligne, 400, s, WHITE)
        y_marque = min(bas, top + s + (len(lignes) - 1) * lh + sb * 1.9)
    else:
        y_marque = min(bas, y + sb * 2.2)
    marque = p.get("marque", "").strip().upper()
    if marque:
        s = _ajuster(marque, 700, sb, tw, 0.6)
        _ecrire(d, tx, y_marque, marque, 700, s, WHITE)


def _offre(img, p, z, k, centre_v):
    x, y, w, h = z
    if p.get("mode") == "mot":
        hp = min(215 * k, h * 0.6)
        hp = min(hp, w / max(1, _cond_largeur(MOT_PROMO, 1)))
        top = y + (h - hp) / 2 if centre_v else y + 30 * k
        _cond_ecrire(img, x, top + hp, MOT_PROMO, hp, WHITE)
    elif p.get("mode", "prix") == "prix":
        hp = 215 * k
        bw = _largeur_bloc(hp, p)
        if bw > w:
            hp *= w / bw
        top = y + (h - hp) / 2 if centre_v else y + 30 * k
        _dessiner_bloc(img, x, top, hp, p)
    else:
        r = min(w * 0.48, h * 0.48, 140 * k)
        _pastille(img, x + w / 2, y + h / 2 if centre_v else y + r + 60 * k, r, p)


def _case_demi(el, cle, p, photo, x0, y0, w, h, plafond=1.45):
    k = min(plafond, w / 880, h / 1000)
    el.dessiner(cle + "photo", lambda img, dx, dy, sc: _photo(img, photo, _zone((x0, y0, w * 0.56, h * 0.52), dx, dy, sc)))
    el.dessiner(cle + "offre", lambda img, dx, dy, sc: _offre(
        img, p, _zone((x0 + w * 0.6, y0, w * 0.4 + 30, h * 0.5), dx, dy, sc), k * sc, False))
    el.dessiner(cle + "textes", lambda img, dx, dy, sc: _textes(
        img, p, x0 + dx, y0 + h * 0.58 + dy, w * sc, y0 + h * 0.58 + dy + (h * 0.42 - 8 * k) * sc, k * sc))


def _case_ligne(el, cle, p, photo, x0, y0, w, h):
    k = max(0.8, min(1.1, h / 520, w / 1700))
    el.dessiner(cle + "photo", lambda img, dx, dy, sc: _photo(img, photo, _zone((x0, y0, w * 0.32, h), dx, dy, sc)))
    el.dessiner(cle + "textes", lambda img, dx, dy, sc: _textes(
        img, p, x0 + w * 0.35 + dx, y0 + h * 0.08 + dy, w * 0.4 * sc, y0 + h * 0.08 + dy + h * 0.86 * sc, k * sc))
    el.dessiner(cle + "offre", lambda img, dx, dy, sc: _offre(
        img, p, _zone((x0 + w * 0.78, y0, w * 0.22 + 30, h), dx, dy, sc), k * sc, True))


def plan(n: int) -> list[dict]:
    """Cases des produits selon leur nombre : 1-2 en grand, 3 en lignes, 4 et 6 en grille, 5 comme le modèle."""
    haut, bas, g = 610, 3520, 50
    gauche, droite, cw, fw = 150, 1060, 800, 1710
    lignes = {1: ["grand"], 2: ["grand", "grand"], 3: ["ligne"] * 3, 4: ["demi"] * 2, 5: ["demi", "demi", "ligne"],
              6: ["demi"] * 3}[n]
    poids = [0.46 if (r == "ligne" and n == 5) else 1 for r in lignes]
    dispo = bas - haut - g * (len(lignes) - 1)
    y, i, sortie = haut, 0, []
    for r, pw in zip(lignes, poids):
        h = dispo * pw / sum(poids)
        if r == "demi":
            for cx in (gauche, droite):
                if i < n:
                    sortie.append({"t": "demi", "x": cx, "y": y, "w": cw, "h": h, "i": i})
                    i += 1
        else:
            sortie.append({"t": r, "x": gauche, "y": y, "w": fw, "h": h, "i": i})
            i += 1
        y += h + g
    return sortie


# --------------------------------------------------------------------------- dates
def _jour(n):
    return [("1", False), ("er", True)] if n == 1 else [(str(n), False)]


def textes_dates(debut, fin):
    """Segments (texte, en exposant) des deux lignes de l'en-tête et de la mention de bas de page."""
    if not debut or not fin:
        return None
    cap = lambda s: s[0].upper() + s[1:]
    if (debut.month, debut.year) == (fin.month, fin.year):
        return {"l1": [("du ", False), *_jour(debut.day), (f" au {fin.day}", False)],
                "l2": [(f"{cap(MOIS[fin.month - 1])} {fin.year}", False)],
                "f": [("*du ", False), *_jour(debut.day), (f" au {fin.day} {cap(MOIS[fin.month - 1])} {fin.year}", False)]}
    an1 = f" {debut.year}" if debut.year != fin.year else ""
    return {"l1": [("du ", False), *_jour(debut.day), (f" {MOIS[debut.month - 1]}{an1}", False)],
            "l2": [("au ", False), *_jour(fin.day), (f" {MOIS[fin.month - 1]} {fin.year}", False)],
            "f": [("*du ", False), *_jour(debut.day), (f" {MOIS[debut.month - 1]}{an1} au ", False), *_jour(fin.day),
                  (f" {MOIS[fin.month - 1]} {fin.year}", False)]}


def _seg_largeur(segs, poids, s):
    return sum(_largeur(t, poids, s * 0.55 if sup else s) for t, sup in segs)


def _seg_ecrire(d, segs, poids, s, x, y, couleur):
    for t, sup in segs:
        taille = s * 0.55 if sup else s
        _ecrire(d, x, y - s * 0.38 if sup else y, t, poids, taille, couleur)
        x += _largeur(t, poids, taille)
    return x


# --------------------------------------------------------------------------- éléments déplaçables
class _Elements:
    """Ajustements faits sur l'aperçu (déplacement, taille) et cadres des éléments dessinés.

    ajust : {clé: [dx, dy, s]} (dx, dy en fraction de la largeur / hauteur du visuel, s facteur de taille, appliqué
    à partir du coin haut gauche de l'élément). cadres (rempli si fourni) : {clé: [x0, y0, x1, y1]} en fractions,
    mesurés sur ce qui a vraiment été dessiné."""

    def __init__(self, img, ajust=None, cadres=None):
        self.img, self.ajust, self.cadres = img, ajust or {}, cadres
        self._reduit = None

    def a(self, cle):
        v = self.ajust.get(cle) or (0, 0, 1)
        try:
            dx, dy, sc = float(v[0]), float(v[1]), float(v[2])
        except (TypeError, ValueError, IndexError):
            return 0.0, 0.0, 1.0
        return dx * self.img.width, dy * self.img.height, min(4.0, max(0.25, sc))

    def _reduire(self):
        return self.img.resize((self.img.width // 4, self.img.height // 4), Image.NEAREST)

    def dessiner(self, cle, dessin):
        """dessin(img, dx, dy, s) dessine l'élément ; son cadre est relevé par différence avec l'image d'avant."""
        if self.cadres is None:
            dessin(self.img, *self.a(cle))
            return
        if self._reduit is None:
            self._reduit = self._reduire()  # comparaison en quart de taille : rapide, précise à quelques pixels près
        avant = self._reduit
        dessin(self.img, *self.a(cle))
        self._reduit = self._reduire()
        boite = ImageChops.difference(avant, self._reduit).getbbox(alpha_only=False)
        if boite:
            boite = [max(0, boite[0] * 4 - 4), max(0, boite[1] * 4 - 4), min(self.img.width, boite[2] * 4 + 4),
                     min(self.img.height, boite[3] * 4 + 4)]
            w, h = self.img.size
            self.cadres[cle] = [boite[0] / w, boite[1] / h, boite[2] / w, boite[3] / h]


def _zone(z, dx, dy, sc):
    return (z[0] + dx, z[1] + dy, z[2] * sc, z[3] * sc)


# --------------------------------------------------------------------------- rendu
@lru_cache(maxsize=1)
def _fond() -> Image.Image:
    return Image.open(DOSSIER / "fond.jpg").convert("RGBA").resize((W, H), Image.LANCZOS)


def _entete(el, operation, droite, b1, b2, s0, wmax, smin, bt, st, dt_titre):
    """Dates (deux lignes alignées à droite) et titre, déplaçables."""
    dt = textes_dates(operation.get("debut"), operation.get("fin"))
    if dt:
        def dates(img, dx, dy, sc):
            d = ImageDraw.Draw(img)
            s = s0
            while max(_seg_largeur(dt["l1"], 700, s), _seg_largeur(dt["l2"], 700, s)) > wmax and s > smin:
                s -= 2
            s *= sc
            for segs, b in ((dt["l1"], b1), (dt["l2"], b1 + (b2 - b1) * sc)):
                _seg_ecrire(d, segs, 700, s, droite + dx - _seg_largeur(segs, 700, s), b + dy, WHITE)
        el.dessiner("dates", dates)
    titre = (operation.get("titre") or "").strip()
    if titre:
        def tit(img, dx, dy, sc):
            s = _ajuster(titre, 700, st, 1000, 0.4) * sc
            _ecrire(ImageDraw.Draw(img), droite - dt_titre + dx - _largeur(titre, 700, s), bt + dy, titre, 700, s, YEL)
        el.dessiner("titre", tit)
    return dt


def rendu(operation: dict, produits: list[dict], photos: list, ajust=None, cadres=None) -> Image.Image:
    """operation : debut, fin (date), titre, mref ; produits : dicts (voir produit_vide) ; photos : image RGBA
    détourée ou None, dans le même ordre. ajust / cadres : voir _Elements (clés « dates », « titre » et
    « <uid>:photo|offre|textes »). Retourne l'image RGB 2000 × 3750."""
    img = _fond().copy()
    el = _Elements(img, ajust, cadres)
    dt = _entete(el, operation, 1100, 250, 350, 100, 960, 50, 505, 160, 0)
    produits = list(produits)[:MAX_PRODUITS]
    photos = list(photos) + [None] * (len(produits) - len(photos))
    if produits:
        for c in plan(len(produits)):
            p, ph = produits[c["i"]], photos[c["i"]]
            cle = f"{p.get('uid', c['i'])}:"
            if c["t"] == "demi":
                _case_demi(el, cle, p, ph, c["x"], c["y"], c["w"], c["h"])
            elif c["t"] == "grand":
                _case_demi(el, cle, p, ph, c["x"], c["y"], c["w"], c["h"], 1.8)
            else:
                _case_ligne(el, cle, p, ph, c["x"], c["y"], c["w"], c["h"])
    d = ImageDraw.Draw(img)
    fs = 28
    fin_mention = ". Dans la limite des stocks disponibles. Visuels non contractuels."
    mention = [*dt["f"], (fin_mention, False)] if dt else [("*Dans la limite des stocks disponibles. Visuels non "
                                                             "contractuels.", False)]
    rw = _seg_largeur(mention, 400, fs)
    _seg_ecrire(d, mention, 400, fs, 1905 - rw, 3633, WHITE)
    mref = (operation.get("mref") or "").strip()
    if mref and any(p.get("mode", "prix") == "prix" and montant(p.get("ref")) for p in produits):
        lw = _largeur(mref, 400, fs)
        meme_ligne = lw + rw + 60 < 1612
        _ecrire(d, 293 if meme_ligne else 1905 - lw, 3633 if meme_ligne else 3588, mref, 400, fs, WHITE)
    return img.convert("RGB")


@lru_cache(maxsize=1)
def _fond_produit() -> Image.Image:
    return Image.open(DOSSIER / "fond_produit.jpg").convert("RGBA").resize((WP, HP), Image.LANCZOS)


def _textes_produit(img, p, tx, y, sc):
    """Nom, précision, descriptif et marque du visuel « produit seul » ; retourne la ligne de base de la marque
    (img None : mesure seulement)."""
    d = ImageDraw.Draw(img) if img is not None else None
    ecrire = (lambda *a: _ecrire(d, *a)) if d else (lambda *a: None)
    tw, large = 1180 * sc, 1600 * sc
    nom = (p.get("nom") or "").strip()
    if nom:
        s = _ajuster(nom, 700, 72 * sc, large, 0.6)
        for ligne in _couper(nom, 700, s, large)[:2]:
            y += s * 1.1
            ecrire(tx, y, ligne, 700, s, WHITE)
    sous = (p.get("sous") or "").strip()
    if sous:
        s = _ajuster(sous, 600, 52 * sc, large, 0.6)
        y += s * 1.2
        ecrire(tx, y, sous, 600, s, WHITE)
    desc = (p.get("desc") or "").strip() if p.get("show_desc") else ""
    if desc:
        s = 46 * sc
        while True:
            lignes = _couper(desc, 400, s, tw)
            if len(lignes) <= 7 or s <= 34 * sc:
                break
            s -= sc
        y += 70 * sc
        for ligne in lignes[:8]:
            y += s * 1.35
            ecrire(tx, y, ligne, 400, s, WHITE)
    marque = (p.get("marque") or "").strip().upper()
    y += 120 * sc if (desc or sous or nom) else 0
    if marque:
        s = _ajuster(marque, 700, 70 * sc, large, 0.6)
        ecrire(tx, y, marque, 700, s, WHITE)
    return y


def rendu_produit(operation: dict, p: dict, photo, ajust=None, cadres=None) -> Image.Image:
    """Visuel « produit seul » (2160 × 2700) : en-tête dates + CALI PROMO, nom, précision, descriptif, marque,
    grande offre en bas à gauche (mot PROMO, prix ou pastille) et photo en bas à droite. ajust / cadres : voir
    _Elements (clés « dates », « titre », « textes », « photo », « offre »)."""
    img = _fond_produit().copy()
    el = _Elements(img, ajust, cadres)
    _entete(el, operation, 1244, 364, 466, 112, 940, 56, 640, 150, 12)
    tx = 304
    el.dessiner("textes", lambda im, dx, dy, sc: _textes_produit(im, p, tx + dx, 840 + dy, sc))
    # photo en bas à droite, sous les textes (place calculée sans les ajustements, pour qu'elle ne bouge pas avec eux)
    haut_photo = max(1400, _textes_produit(None, p, tx, 840, 1) + 90)
    el.dessiner("photo", lambda im, dx, dy, sc: _photo(
        im, photo, _zone((1120, haut_photo, 840, max(300, 2440 - haut_photo)), dx, dy, sc)))
    # offre en bas à gauche
    mode = p.get("mode", "prix")

    def offre(im, dx, dy, sc):
        if mode == "mot":
            _cond_ecrire(im, tx + dx, 2080 + dy + 370 * sc, MOT_PROMO, 370 * sc, WHITE)
        elif mode == "prix" and montant(p.get("prix")):
            h = 370
            bw = _largeur_bloc(h, p)
            if bw > 800:
                h *= 800 / bw
            _dessiner_bloc(im, tx + dx, 2450 - h + dy, h * sc, p)
        elif mode in ("remise", "pct"):
            _pastille(im, tx + 10 + dx + 250 * sc, 1960 + dy + 250 * sc, 250 * sc, p)
    el.dessiner("offre", offre)
    mref = (operation.get("mref") or "").strip()
    if mref and mode == "prix" and montant(p.get("ref")):
        _ecrire(ImageDraw.Draw(img), tx, 2525, mref, 400, 30, WHITE)
    return img.convert("RGB")


def png(img: Image.Image) -> bytes:
    b = io.BytesIO()
    img.save(b, "PNG", optimize=True)
    return b.getvalue()


def pdf(img: Image.Image, format_=FORMAT_ECRAN) -> bytes:
    """PDF d'une page (800 × 1500 mm pour l'écran, 200 × 250 mm pour le produit seul), l'image en pleine page."""
    lmm, hmm = (LARGEUR_MM, HAUTEUR_MM) if format_ == FORMAT_ECRAN else (LARGEUR_MM_P, HAUTEUR_MM_P)
    from reportlab.lib.units import mm
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas
    j = io.BytesIO()
    img.save(j, "JPEG", quality=92)
    j.seek(0)
    b = io.BytesIO()
    c = canvas.Canvas(b, pagesize=(lmm * mm, hmm * mm))
    c.setTitle("Cali Promo")
    c.drawImage(ImageReader(j), 0, 0, lmm * mm, hmm * mm)
    c.showPage()
    c.save()
    return b.getvalue()


def nom_fichier(debut, extension: str, format_=FORMAT_ECRAN, produit: str = "") -> str:
    if format_ == FORMAT_ECRAN:
        return f"Calipromo-ecran-{debut.isoformat() if debut else 'visuel'}.{extension}"
    court = re.sub(r"[^A-Za-z0-9]+", "-", unicodedata.normalize("NFD", produit or "produit").encode("ascii", "ignore")
                   .decode()).strip("-")[:40] or "produit"
    return f"Calipromo-{court}-{debut.isoformat() if debut else 'visuel'}.{extension}"
