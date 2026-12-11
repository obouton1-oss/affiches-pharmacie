"""Onglet « Cali Promo écran » : visuel du groupement Calipharma (voir calipromo.py pour le dessin).

Le visuel en cours (dates, titre, produits et leurs photos) est gardé par pharmacie dans « calipromo_ecran/ » (brouillon.json
et une photo PNG par produit), et recopié dans la sauvegarde en ligne comme les autres données.

Les champs du formulaire ont leur valeur de référence dans st.session_state.cp (et non seulement dans les widgets) :
Streamlit oublie la valeur d'un widget qui n'est pas affiché pendant un passage (écran de mise en route, par exemple) ;
il est alors simplement recréé depuis cp.
"""
from __future__ import annotations

import base64
import hashlib
import io
import os
import json
import secrets
from datetime import date

import streamlit as st
import streamlit.components.v1 as components
from PIL import Image

import calipromo as cpm
import catalogue
import habillage
import images_produits as ip
import nettoyage
import pharmacie
import sauvegarde

ss = st.session_state
# Même aperçu modifiable que « Créer une affiche » (composant_editeur), en mode simple : déplacer et agrandir
editeur = components.declare_component("editeur_cali", path=str(cpm.ICI / "composant_editeur"))
MAX_HISTORIQUE = 40
NOMS_ELEMENTS = {"photo": "Photo", "offre": "Prix / offre", "textes": "Textes", "dates": "Dates", "titre": "Titre"}
SOUS_DOSSIER = "calipromo_ecran/"
CHAMPS_TEXTE = ("cip", "nom", "sous", "marque", "prix", "ref", "remise", "pct", "desc")
MAX_PROPOSITIONS = 8
COTE_PHOTO = 1000


# --------------------------------------------------------------------------- brouillon sur le disque
def _dossier():
    d = pharmacie.contexte().dossier / SOUS_DOSSIER
    d.mkdir(parents=True, exist_ok=True)
    return d


def _uid() -> str:
    return secrets.token_hex(4)


def _fichier_brouillon(format_):
    return _dossier() / ("brouillon_produit.json" if format_ == cpm.FORMAT_PRODUIT else "brouillon.json")


def _etat_vide(format_=cpm.FORMAT_ECRAN) -> dict:
    return {"format": format_, "debut": None, "fin": None, "titre": cpm.TITRE_DEFAUT, "mref": cpm.MENTION_PRIX_BARRE,
            "produits": [dict(cpm.produit_vide(), uid=_uid())]}


def _charger(format_):
    """Brouillon de la pharmacie connectée pour ce format (ou visuel vide). Les photos sont lues à la demande (voir
    _photo_traitee)."""
    f = _fichier_brouillon(format_)
    try:
        e = json.loads(f.read_text(encoding="utf-8"))
        e["format"] = format_
        if format_ == cpm.FORMAT_PRODUIT:
            e["produits"] = e.get("produits", [])[:1]
        e["produits"] = [dict(cpm.produit_vide(), **p) for p in e.get("produits", [])][:cpm.MAX_PRODUITS]
        for p in e["produits"]:
            p.setdefault("uid", _uid())
        return e
    except Exception:
        e = _etat_vide(format_)
        if format_ == cpm.FORMAT_PRODUIT:  # premier visuel produit seul : mêmes dates et titre que l'écran en cours
            try:
                ecran = json.loads(_fichier_brouillon(cpm.FORMAT_ECRAN).read_text(encoding="utf-8"))
                e.update({k: ecran[k] for k in ("debut", "fin", "titre", "mref") if k in ecran})
            except Exception:
                pass
        return e


def _signature(e) -> str:
    return hashlib.sha1(json.dumps(e, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _enregistrer_brouillon():
    """Écrit le brouillon s'il a changé depuis le dernier enregistrement (et programme sa sauvegarde en ligne)."""
    sig = _signature(ss.cp)
    if ss.get("cp_sig") == sig:
        return
    ss.cp_sig = sig
    f = _fichier_brouillon(ss.cp.get("format"))
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(ss.cp, ensure_ascii=False), encoding="utf-8")
    tmp.replace(f)
    sauvegarde.planifier(SOUS_DOSSIER + f.name)


def _fichier_photo(uid):
    return _dossier() / f"photo_{uid}.png"


def _poser_photo(uid, img: Image.Image | None):
    """Photo d'origine d'un produit (avant détourage), gardée sur le disque seulement (mémoire du serveur partagé) :
    la session ne garde que la version prête à poser (voir _photo_traitee)."""
    ss.cp_versions[uid] = ss.cp_versions.get(uid, 0) + 1
    ss.cp_traitees.pop(uid, None)
    ss.cp_cles.pop(uid, None)
    f = _fichier_photo(uid)
    if img is None:
        f.unlink(missing_ok=True)
        sauvegarde.supprimer(SOUS_DOSSIER + f.name)
        return
    img = img.convert("RGBA")
    img.thumbnail((COTE_PHOTO, COTE_PHOTO))  # assez pour la plus grande case du visuel (environ 960 pixels)
    img.save(f, "PNG")
    sauvegarde.planifier(SOUS_DOSSIER + f.name)


def _pour_navigateur(img) -> str:
    """Image réduite (640 px) en data URL JPEG, pour le détourage par IA dans le navigateur (voir app.py)."""
    petite = img.convert("RGB").copy()
    petite.thumbnail((640, 640), Image.LANCZOS)
    tampon = io.BytesIO()
    petite.save(tampon, format="JPEG", quality=88)
    return "data:image/jpeg;base64," + base64.b64encode(tampon.getvalue()).decode("ascii")


def _ia_possible() -> bool:
    return os.environ.get("AFFICHES_DETOURAGE_SERVEUR", "") != "1" and not ss.get("nav_ko", False)


def _adoucir(rgba):
    """Contour du détourage par IA adouci d'un pixel (le masque est net, en escalier sur le fond rouge), puis recadré."""
    from PIL import ImageFilter
    rgba = rgba.convert("RGBA")
    alpha = rgba.getchannel("A").filter(ImageFilter.GaussianBlur(max(0.8, max(rgba.size) / 1200)))
    rgba.putalpha(alpha)
    return cpm.recadrer(rgba)


def _detourer(brute, masque):
    """Retrait du fond : on compare le détourage par IA (masque du navigateur, ou du serveur si le navigateur ne peut
    pas) au retrait du fond uni. L'IA est gardée si elle retrouve tout l'objet (elle enlève mieux les ombres) ;
    sinon (boîte blanche sur fond blanc, que l'IA découpe en morceaux) on garde le retrait du fond uni."""
    import numpy as np
    petite = brute.copy()
    petite.thumbnail((1400, 1400))
    objet = cpm.masque_fond_uni(petite)
    fond_blanc = Image.new("RGB", brute.size, "white")
    fond_blanc.paste(brute, mask=brute.getchannel("A"))
    rgba = None
    if masque is not None:
        rgba = nettoyage.rgba_depuis_masque(fond_blanc, Image.open(io.BytesIO(masque)))
    elif objet is None and not _ia_possible() and nettoyage.rembg_disponible():
        with nettoyage.VERROU_CALCUL:  # navigateur incapable et fond non uni : même modèle, sur le serveur
            try:
                rgba = nettoyage._detourage_ia(fond_blanc)
            finally:
                nettoyage._liberer_session()
    if rgba is not None and objet is not None:
        ia = np.array(rgba.getchannel("A").resize(petite.size)) > 127
        if (ia & (objet > 0)).sum() < 0.9 * max(1, int(objet.sum())):
            rgba = None  # l'IA a perdu une partie de l'objet
    if rgba is not None:
        return _adoucir(rgba)
    if objet is not None:
        return cpm.appliquer_masque(petite, objet)
    return cpm.recadrer(brute)


def _photo_traitee(p):
    """Photo prête à poser sur le visuel. Fond retiré par le même détourage par IA que l'onglet « Créer une affiche »
    (calculé dans le navigateur : le masque arrive au passage suivant ; en attendant, retrait du fond blanc relié aux
    bords), ou simplement recadrée si la case est décochée."""
    uid = p["uid"]
    version = ss.cp_versions.get(uid, 0)
    f = _fichier_photo(uid)
    info = ss.cp_cles.get(uid)
    if p.get("detour") and f.exists() and (not info or info[0] != version):
        try:
            with Image.open(f) as brute:
                brute = brute.convert("RGBA")
                fond_blanc = Image.new("RGB", brute.size, "white")
                fond_blanc.paste(brute, mask=brute.getchannel("A"))
                info = (version, nettoyage.cle_image(fond_blanc), _pour_navigateur(fond_blanc))
        except Exception:
            info = (version, None, None)
        ss.cp_cles[uid] = info
    masque = None
    if p.get("detour") and info and info[1]:
        masque = ss.get("masques_nav", {}).get(info[1])
        if masque is None and _ia_possible() and "a_detourer" in ss:
            ss.a_detourer[info[1]] = info[2]  # envoyé au navigateur à la fin de ce passage (voir app.py)
    cle = (version, bool(p.get("detour")), masque is not None)
    memo = ss.cp_traitees.get(uid)
    if memo and memo[0] == cle:
        return memo[1]
    img = None
    if f.exists():
        try:
            with Image.open(f) as brute:
                brute = brute.convert("RGBA")
                if not p.get("detour"):
                    img = cpm.recadrer(brute)
                else:
                    img = _detourer(brute, masque)
        except Exception:
            img = None
    ss.cp_traitees[uid] = (cle, img)
    return img


# --------------------------------------------------------------------------- état de la session
def _initialiser(format_):
    """Visuel en cours de ce format (un brouillon par format : l'écran et le produit seul sont deux onglets)."""
    if "cp" not in ss or ss.get("cp_pharmacie") != pharmacie.contexte().id:
        ss.cp_etats = {}
        ss.cp_pharmacie = pharmacie.contexte().id
        ss.cp_versions, ss.cp_traitees, ss.cp_props, ss.cp_cles = {}, {}, {}, {}
        ss.cp_import_n = 0
        ss.cp_chercher = None
        ss.cp_msg = ""
        ss.cp_format_actif = None
    if ss.get("cp_format_actif") != format_:
        if ss.get("cp_format_actif") and "cp" in ss:
            ss.cp_etats[ss.cp_format_actif] = ss.cp
        ss.cp = ss.cp_etats.get(format_) or _charger(format_)
        ss.cp_format_actif = format_
        ss.cp_sig = _signature(ss.cp)
        ss.cp_actif, ss.cp_hist, ss.cp_redo, ss.cp_cadres = None, [], [], {}
        ss.pop("cp_rendu", None)
        _oublier_widgets()
    for cle, defaut in (("cp_actif", None), ("cp_hist", []), ("cp_redo", []), ("cp_ev_traites", []), ("cp_cadres", {})):
        if cle not in ss:
            ss[cle] = defaut


def _oublier_widgets():
    """Les widgets seront recréés depuis ss.cp au prochain affichage."""
    for cle in [k for k in ss.keys() if isinstance(k, str) and k.startswith("cpw_")]:
        del ss[cle]


def _cle(uid, champ):
    return f"cpw_{uid}_{champ}"


def _amorcer(cle, valeur):
    """Valeur de départ d'un widget (seulement s'il n'existe pas encore dans la session)."""
    if cle not in ss:
        ss[cle] = valeur


def _vers_date(v):
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(v) if v else None
    except Exception:
        return None


# --------------------------------------------------------------------------- actions
def _ajouter():
    if len(ss.cp["produits"]) < cpm.MAX_PRODUITS:
        ss.cp["produits"].append(dict(cpm.produit_vide(), uid=_uid()))


def _supprimer(uid):
    ss.cp["produits"] = [p for p in ss.cp["produits"] if p["uid"] != uid]
    _poser_photo(uid, None)
    ss.cp_props.pop(uid, None)


def _deplacer(i, sens):
    ps = ss.cp["produits"]
    j = i + sens
    if 0 <= j < len(ps):
        ps[i], ps[j] = ps[j], ps[i]


def _charger_exemple():
    for p in ss.cp["produits"]:
        _poser_photo(p["uid"], None)
    ex = cpm.EXEMPLE
    format_ = ss.cp.get("format", cpm.FORMAT_ECRAN)
    ss.cp = {"format": format_, "debut": ex["debut"].isoformat(), "fin": ex["fin"].isoformat(), "titre": ex["titre"],
             "mref": ex["mref"], "produits": [], "ajust": ss.cp.get("ajust", {})}
    ss.cp_props = {}
    for e in ex["produits"][:1] if format_ == cpm.FORMAT_PRODUIT else ex["produits"]:
        p = dict(cpm.produit_vide(), **{k: v for k, v in e.items() if k != "photo"}, uid=_uid())
        ss.cp["produits"].append(p)
        _poser_photo(p["uid"], cpm.photo_exemple(e["photo"]))
    _oublier_widgets()


def _tout_effacer():
    for p in ss.cp["produits"]:
        _poser_photo(p["uid"], None)
    garde = {k: ss.cp.get(k) for k in ("format", "debut", "fin", "ajust")}
    ss.cp = dict(_etat_vide(ss.cp.get("format", cpm.FORMAT_ECRAN)), **garde)
    ss.cp_props = {}
    _oublier_widgets()


def _demander_recherche(uid):
    ss.cp_chercher = uid


def _choisir_proposition(uid, i):
    props = ss.cp_props.get(uid) or []
    if i >= len(props):
        return
    try:
        img = ip.obtenir_image(props[i])
        _poser_photo(uid, ip.rogner_marges_blanches(img))
        ss.cp_msg = "Photo choisie."
    except Exception:
        ss.cp_msg = "Téléchargement de cette photo impossible : en choisir une autre, ou importer la photo."


def _nom_du_catalogue(code):
    for c, nom, marque in catalogue.charger():
        if c == code:
            return catalogue.separer(nom, marque)
    return None


def _rechercher(p):
    """Recherche de la photo par code CIP/EAN : catalogue de la pharmacie, bases produits, sites marchands et moteurs
    d'images (le même moteur que l'onglet « Créer une affiche »). Remplit aussi le nom et la marque s'ils sont vides."""
    uid = p["uid"]
    code = ip.nettoyer_code(p.get("cip", ""))
    if len(code) not in (8, 12, 13):
        ss.cp_msg = "Code invalide : saisir un CIP13 ou un EAN de 13 chiffres."
        return
    with st.status("Recherche de la plus belle photo (bases produits, sites marchands, moteurs d'images)…",
                   expanded=False) as statut:
        connu = _nom_du_catalogue(code)
        img_base, marque, detail, _journal = ip.rechercher(code)
        if connu:
            marque, detail = connu[0] or marque, connu[1] or detail
        base = None
        if img_base is not None:
            try:
                base = ip.candidat_base(img_base, img_base.info.get("source", ""), img_base.info.get("url", ""))
            except Exception:
                base = None
        res = ip.rechercher_visuels(code, nom=catalogue.nom_complet(marque, detail), image_base=base,
                                    progression=lambda t: statut.update(label=t))
        statut.update(label="Recherche terminée", state="complete")
    if not marque and not detail and res.get("nom"):
        marque, detail = catalogue.separer(res["nom"], res.get("marque", ""))
    if not p.get("nom") and (detail or marque):
        p["nom"] = detail or marque
        ss.pop(_cle(uid, "nom"), None)
    if not p.get("marque") and marque:
        p["marque"] = marque
        ss.pop(_cle(uid, "marque"), None)
    photos = res.get("photos") or []
    ss.cp_props[uid] = [{k: v for k, v in ph.items() if not k.startswith("_")} for ph in photos[:MAX_PROPOSITIONS]]
    meilleure = next((ph for ph in photos if ph.get("niveau") in ("base", "fort", "moyen", "indice")), None)
    if meilleure is None and img_base is not None:
        _poser_photo(uid, img_base)
        ss.cp_msg = "Photo trouvée dans les bases produits."
    elif meilleure is not None:
        try:
            _poser_photo(uid, ip.rogner_marges_blanches(ip.obtenir_image(meilleure)))
            ss.cp_msg = "Photo trouvée. D'autres propositions sont affichées sous le produit."
        except Exception:
            ss.cp_msg = "Photo à choisir parmi les propositions."
    elif photos:
        ss.cp_msg = "Aucune photo sûre : choisir parmi les propositions, ou importer la photo."
    else:
        ss.cp_msg = "Aucune photo trouvée pour ce code : importer la photo."


# --------------------------------------------------------------------------- affichage
def _texte(p, champ, libelle, colonne=st, **options):
    cle = _cle(p["uid"], champ)
    _amorcer(cle, p.get(champ, ""))
    p[champ] = colonne.text_input(libelle, key=cle, **options).strip()
    return p[champ]


def _carte_produit(i, p, n):
    uid = p["uid"]
    with st.container(border=True):
        if ss.cp.get("format") == cpm.FORMAT_PRODUIT:
            t, b3 = st.columns([8, 1], vertical_alignment="center")
            t.markdown("**Produit**" + (f" · {p['nom']}" if p.get("nom") else ""))
            b1 = b2 = None
        else:
            t, b1, b2, b3 = st.columns([6, 1, 1, 1], vertical_alignment="center")
            t.markdown(f"**Produit {i + 1}**" + (f" · {p['nom']}" if p.get("nom") else ""))
        if b1 is not None:
            b1.button("↑", key=f"cp_haut_{uid}", on_click=_deplacer, args=(i, -1), disabled=i == 0,
                      help="Monter", use_container_width=True)
            b2.button("↓", key=f"cp_bas_{uid}", on_click=_deplacer, args=(i, 1), disabled=i == n - 1,
                      help="Descendre", use_container_width=True)
        b3.button("✕", key=f"cp_sup_{uid}", on_click=_supprimer, args=(uid,), help="Retirer ce produit",
                  use_container_width=True)

        c1, c2 = st.columns([3, 2], vertical_alignment="bottom")
        _texte(p, "cip", "Code CIP / EAN", c1, placeholder="3400930000000")
        c2.button("Chercher la photo", key=f"cp_cher_{uid}", icon=":material/search:", on_click=_demander_recherche,
                  args=(uid,), disabled=not p.get("cip"), use_container_width=True)
        if ss.cp_chercher == uid:
            ss.cp_chercher = None
            _rechercher(p)
            st.rerun()

        photo = _photo_traitee(p)
        m1, m2 = st.columns([1, 3], vertical_alignment="center")
        if photo is not None:
            fond = Image.new("RGBA", photo.size, (215, 16, 22, 255))
            fond.alpha_composite(photo)
            m1.image(fond.convert("RGB"), use_container_width=True)
        else:
            m1.caption("Pas encore de photo")
        with m2:
            fichier = st.file_uploader("Importer une photo", type=["png", "jpg", "jpeg", "webp"],
                                       key=f"cp_import_{uid}_{ss.cp_import_n}", label_visibility="collapsed")
            if fichier is not None:
                try:
                    _poser_photo(uid, ip.image_depuis_octets(fichier.getvalue()))
                except Exception:
                    ss.cp_msg = "Image illisible."
                ss.cp_import_n += 1
                st.rerun()
            cle = _cle(uid, "detour")
            _amorcer(cle, bool(p.get("detour", True)))
            p["detour"] = st.checkbox("Retirer le fond (détourage automatique)", key=cle)
            info = ss.cp_cles.get(uid)
            if (p["detour"] and photo is not None and info and info[1] and _ia_possible()
                    and info[1] not in ss.get("masques_nav", {})):
                st.caption("Détourage en cours sur votre ordinateur…")
        props = ss.cp_props.get(uid)
        if props:
            with st.expander(f"Autres photos proposées ({len(props)})"):
                cols = st.columns(4)
                for j, ph in enumerate(props):
                    with cols[j % 4]:
                        m = ph.get("miniature")
                        if m is not None:
                            st.image(m, use_container_width=True)
                        st.button("Choisir", key=f"cp_choix_{uid}_{j}", on_click=_choisir_proposition, args=(uid, j),
                                  use_container_width=True)

        _texte(p, "nom", "Nom du produit")
        a, b = st.columns(2)
        _texte(p, "sous", "Précision (forme, contenance)", a)
        _texte(p, "marque", "Marque", b)

        cle = _cle(uid, "mode")
        _amorcer(cle, p.get("mode", "prix"))
        p["mode"] = st.radio("Type d'offre", list(cpm.MODES), format_func=cpm.MODES.get, key=cle, horizontal=True)
        a, b = st.columns(2)
        if p["mode"] == "prix":
            _texte(p, "prix", "Prix promo (€)", a, placeholder="5,95")
            _texte(p, "ref", "Prix barré (€), facultatif", b, placeholder="8,85")
            if p.get("prix") and not cpm.montant(p["prix"]):
                st.warning("Prix illisible : écrire par exemple 5,95.")
        elif p["mode"] == "remise":
            _texte(p, "remise", "Remise (€)", a, placeholder="1")
        else:
            _texte(p, "pct", "Remise (%)", a, placeholder="20")

        cle = _cle(uid, "show_desc")
        _amorcer(cle, bool(p.get("show_desc")))
        p["show_desc"] = st.checkbox("Afficher un descriptif", key=cle)
        if p["show_desc"]:
            cle = _cle(uid, "desc")
            _amorcer(cle, p.get("desc", ""))
            p["desc"] = st.text_area("Descriptif", key=cle, height=110)
            st.caption("Pour un médicament, sans descriptif : nom, forme, contenance et prix suffisent.")


# --------------------------------------------------------------------------- retouches sur l'aperçu
def _ajust() -> dict:
    """Ajustements (déplacement, taille) du format en cours : {élément: [dx, dy, s]}."""
    tous = ss.cp.setdefault("ajust", {})
    if not isinstance(tous, dict):
        tous = ss.cp["ajust"] = {}
    fmt = ss.cp.get("format", cpm.FORMAT_ECRAN)
    if not isinstance(tous.get(fmt), dict):
        tous[fmt] = {}
    return tous[fmt]


def _memoriser_ajust():
    ss.cp_hist = (ss.cp_hist + [json.dumps(ss.cp.get("ajust", {}))])[-MAX_HISTORIQUE:]
    ss.cp_redo = []


def _tout_replacer():
    _memoriser_ajust()
    ss.cp.setdefault("ajust", {})[ss.cp.get("format", cpm.FORMAT_ECRAN)] = {}
    ss.cp_actif = None


def _un_geste(e, mesurer):
    """Applique un geste envoyé par l'aperçu. mesurer(ajust) : cadres des éléments avec ces ajustements."""
    action = e.get("action")
    if action == "deselect":
        ss.cp_actif = None
        return
    if action in ("annuler", "retablir"):
        pile, autre = (ss.cp_hist, ss.cp_redo) if action == "annuler" else (ss.cp_redo, ss.cp_hist)
        if pile:
            autre.append(json.dumps(ss.cp.get("ajust", {})))
            ss.cp["ajust"] = json.loads(pile.pop())
        return
    el = e.get("el")
    if not isinstance(el, str) or el not in ss.cp_cadres:
        return
    aj = _ajust()
    if e.get("clic"):
        ss.cp_actif = el
        return
    ss.cp_actif = el
    if action == "reinit":
        if el in aj:
            _memoriser_ajust()
            aj.pop(el, None)
        return
    v = list(aj.get(el) or [0.0, 0.0, 1.0])
    if action == "taille":
        ds = float(e.get("facteur") or 1)
    elif action is None:
        ds = float(e.get("ds") or 1)
        v[0] += float(e.get("ddx") or 0)
        v[1] += float(e.get("ddy") or 0)
    else:
        return
    _memoriser_ajust()
    if abs(ds - 1) > 0.001:
        ancien = ss.cp_cadres.get(el)
        v[2] = min(4.0, max(0.25, v[2] * ds))
        aj[el] = v
        nouveau = mesurer(aj).get(el)
        if ancien and nouveau:  # agrandi autour de son centre, comme sur l'aperçu
            v[0] += (ancien[0] + ancien[2] - nouveau[0] - nouveau[2]) / 2
            v[1] += (ancien[1] + ancien[3] - nouveau[1] - nouveau[3]) / 2
    aj[el] = [round(x, 4) for x in v]


def _gestes(mesurer):
    """Gestes reçus de l'aperçu depuis le passage précédent (un lot, renvoyé tant qu'il n'est pas confirmé)."""
    ev = ss.get("cp_editeur")
    if not isinstance(ev, dict) or ev.get("ts") is None or ev.get("ts") == ss.get("cp_dernier_ev"):
        return
    ss.cp_dernier_ev = ev["ts"]
    for e in (ev.get("lot") or [])[:20]:
        if not isinstance(e, dict) or e.get("id") is None or e["id"] in ss.cp_ev_traites:
            continue
        ss.cp_ev_traites = (ss.cp_ev_traites + [e["id"]])[-40:]
        try:
            _un_geste(e, mesurer)
        except (TypeError, ValueError, KeyError):
            pass


def _noms_elements(cadres, produits):
    noms = {}
    par_uid = {p.get("uid"): (i, p) for i, p in enumerate(produits)}
    for cle in cadres:
        uid, _, quoi = cle.rpartition(":")
        nom = NOMS_ELEMENTS.get(quoi, quoi)
        if uid in par_uid:
            i, p = par_uid[uid]
            nom += f" — {(p.get('nom') or '').strip() or f'produit {i + 1}'}"
        noms[cle] = nom
    return noms


def _data_url(img) -> str:
    tampon = io.BytesIO()
    img.convert("RGB").save(tampon, format="JPEG", quality=90)
    return "data:image/jpeg;base64," + base64.b64encode(tampon.getvalue()).decode("ascii")


def afficher(format_=cpm.FORMAT_ECRAN):
    """Onglet du format donné : écran (1 à 6 produits) ou produit seul."""
    _initialiser(format_)
    cp = ss.cp
    if ss.cp_msg:
        st.toast(ss.cp_msg)
        ss.cp_msg = ""
    gauche, droite = st.columns([3, 2], gap="large")
    with gauche:
        seul = format_ == cpm.FORMAT_PRODUIT
        st.caption(("Visuel CALI PROMO « produit seul » (1080 × 1350, rayon et réseaux sociaux)" if seul else
                    "Visuel CALI PROMO pour les écrans (800 × 1500 mm, 1 à 6 produits)")
                   + " du groupement Calipharma. La trame, le cadre et le logo sont fixes ; la photo se trouve à partir "
                     "du code CIP ; chaque élément se déplace et se redimensionne sur l'aperçu. Le visuel en cours est "
                     "gardé d'une visite à l'autre.")
        with st.container(border=True):
            habillage.titre_etape(1, "Opération", fait=bool(cp.get("debut") and cp.get("fin")))
            d1, d2 = st.columns(2)
            _amorcer("cpw_debut", _vers_date(cp.get("debut")))
            _amorcer("cpw_fin", _vers_date(cp.get("fin")))
            debut = d1.date_input("Du", key="cpw_debut", format="DD/MM/YYYY")
            fin = d2.date_input("Au", key="cpw_fin", format="DD/MM/YYYY")
            cp["debut"] = debut.isoformat() if isinstance(debut, date) else None
            cp["fin"] = fin.isoformat() if isinstance(fin, date) else None
            if debut and fin and fin < debut:
                st.warning("La date de fin est avant la date de début.")
            _amorcer("cpw_titre", cp.get("titre", ""))
            cp["titre"] = st.text_input("Titre", key="cpw_titre")
            _amorcer("cpw_mref", cp.get("mref", ""))
            cp["mref"] = st.text_input("Mention du prix barré (bas du visuel)", key="cpw_mref")
            st.caption("Le prix barré doit être le prix le plus bas pratiqué dans la pharmacie au cours des 30 jours "
                       "précédant l'offre.")

        if seul and not cp["produits"]:
            _ajouter()
        n = len(cp["produits"])
        if seul:
            habillage.titre_etape(2, "Produit", fait=bool(cp["produits"][0].get("nom")))
        else:
            habillage.titre_etape(2, f"Produits ({n} sur {cpm.MAX_PRODUITS})", fait=bool(cp["produits"]))
        for i, p in enumerate(list(cp["produits"])[:1] if seul else list(cp["produits"])):
            _carte_produit(i, p, n)
        if seul:
            r2, r3 = st.columns(2)
        else:
            r1, r2, r3 = st.columns(3)
            r1.button("Ajouter un produit", icon=":material/add:", on_click=_ajouter, type="primary",
                      disabled=n >= cpm.MAX_PRODUITS, use_container_width=True)
        r2.button("Charger l'exemple de novembre", on_click=_charger_exemple, use_container_width=True)
        r3.button("Tout effacer", on_click=_tout_effacer, use_container_width=True,
                  help="Retirer tous les produits (les dates sont gardées)")

    _enregistrer_brouillon()

    # aperçu toujours visible pendant la saisie (colonne collée en haut de l'écran), réduit à la hauteur de la fenêtre
    st.html("<style>[data-testid='stColumn']:has(.st-key-cp_apercu){position:sticky;top:3.75rem;align-self:flex-start}"
            "</style>")
    with droite, st.container(key="cp_apercu"):
        operation = {"debut": _vers_date(cp.get("debut")), "fin": _vers_date(cp.get("fin")),
                     "titre": cp.get("titre", ""), "mref": cp.get("mref", "")}
        produits = cp["produits"]
        photos = [_photo_traitee(p) for p in produits]

        def dessiner(ajust=None, cadres=None):
            ajust = _ajust() if ajust is None else ajust
            if seul:
                return cpm.rendu_produit(operation, produits[0] if produits else cpm.produit_vide(),
                                         photos[0] if photos else None, ajust, cadres)
            return cpm.rendu(operation, produits, photos, ajust, cadres)

        def mesurer(ajust):
            cadres = {}
            dessiner(ajust, cadres)
            return cadres

        _gestes(mesurer)
        _enregistrer_brouillon()  # les gestes ont pu changer la mise en page
        cle_rendu = (ss.cp_sig, tuple(id(ph) for ph in photos))
        if ss.get("cp_rendu", (None,))[0] != cle_rendu:  # dessin refait seulement si le visuel a changé
            cadres = {}
            img = dessiner(cadres=cadres)
            ss.cp_cadres = cadres
            ss.cp_rendu = (cle_rendu, _data_url(img.resize((800, 1000) if seul else (750, 1406), Image.LANCZOS)))
        cadres = ss.cp_cadres
        actif = ss.cp_actif if ss.cp_actif in cadres else None
        editeur(image=ss.cp_rendu[1], cadres=cadres, noms=_noms_elements(cadres, produits),
                ratio=(cpm.HP / cpm.WP) if seul else (cpm.H / cpm.W), actif=actif,
                outils={k: {"titre": n, "taille": True, "actions": ["reinit"]}
                        for k, n in _noms_elements(cadres, produits).items()},
                simple=True, polices=[], police_affiche="", themes=[], couleurs=[], formes={}, cadres_texte={},
                accroches={}, accroche_forme="aucune", plein=False, annuler=bool(ss.cp_hist),
                retablir=bool(ss.cp_redo), traites=list(ss.cp_ev_traites)[-20:], reserve=230,
                key="cp_editeur", default=None)
        if _ajust():
            st.button("Remettre toute la mise en page d'origine", icon=":material/restart_alt:",
                      on_click=_tout_replacer, use_container_width=True)
        manque = []
        if not (operation["debut"] and operation["fin"]):
            manque.append("les dates de l'opération")
        if any(not p.get("nom") for p in (produits[:1] if seul else produits)):
            manque.append("le nom de chaque produit")
        if manque:
            st.caption("À compléter : " + ", ".join(manque) + ".")

        def fabriquer_png():  # image en pleine taille refaite au clic (elle n'est pas gardée en mémoire)
            return cpm.png(dessiner())

        def fabriquer_pdf():
            return cpm.pdf(dessiner(), format_)

        nom_produit = produits[0].get("nom", "") if produits else ""
        taille_pdf = "800 × 1500 mm" if not seul else f"{cpm.LARGEUR_MM_P} × {cpm.HAUTEUR_MM_P} mm"

        for libelle, fabrique, ext, mime, typ in (("Télécharger l'image (PNG)", fabriquer_png, "png", "image/png",
                                                  "primary"),
                                                 (f"Télécharger en PDF ({taille_pdf})", fabriquer_pdf, "pdf",
                                                  "application/pdf", "secondary")):
            nom = cpm.nom_fichier(operation["debut"], ext, format_, nom_produit)
            try:
                st.download_button(libelle, fabrique, nom, mime, key=f"cp_tel_{ext}", type=typ,
                                   icon=":material/download:", use_container_width=True, on_click="ignore")
            except Exception:  # version de Streamlit sans téléchargement différé
                st.download_button(libelle, fabrique(), nom, mime, key=f"cp_tel_{ext}", type=typ,
                                   icon=":material/download:", use_container_width=True)
        st.caption(("Image en 2160 × 2700 pixels (double de 1080 × 1350)" if seul else "Image en 2000 × 3750 pixels")
                   + f" ; PDF au format {taille_pdf}. Polices provisoires en attendant celles du graphiste.")
