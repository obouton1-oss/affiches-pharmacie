"""Recherche du visuel et du nom d'un produit à partir de son code CIP13 / EAN13.

Ordre de recherche :
  1. dossier local  images/<code>.(png|jpg|jpeg|webp)   (images déposées à la main ; l'outil n'y écrit rien)
  2. visuel d'une affiche déjà enregistrée pour ce code (historique)
  3. Open Beauty Facts, Open Food Facts, Open Products Facts (bases collaboratives)
  4. Recherche web VÉRIFIÉE (rechercher_visuels) : des moteurs de recherche trouvent des pages qui citent le code ;
     chaque page est ouverte et ne compte que si le code y figure réellement. Aucune liste de sites n'est figée :
     un site qui change d'adresse est retrouvé par le moteur, une page qui ne répond plus est ignorée.
     Les images des moteurs de recherche d'images (DuckDuckGo et Bing Images) dont le titre ou l'adresse cite le
     code ou reprend le nom, et la photo des bases (3), sont mises en concurrence avec celles des pages : toutes
     sont téléchargées et jugées (fond blanc, netteté réelle, produit seul), les doublons retirés, et les plus
     belles proposées d'abord (jamais d'images sans rapport avec le produit).
  5. Import ou collage manuel d'une image (collage depuis le presse-papiers, glisser-déposer, fichier).
Stockage : aucune image trouvée, choisie ou collée n'est conservée sur le disque. Seuls les visuels des affiches
enregistrées le sont, dans l'historique (voir historique.py) ; supprimer l'affiche supprime ses visuels.
"""
import base64
import importlib
import io
import ipaddress
import json
import gc
import re
import threading
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait
from html.parser import HTMLParser
from urllib.parse import unquote, urljoin, urlparse

import requests
from PIL import Image, ImageOps

from chemins import DONNEES

DOSSIER_IMAGES = DONNEES / "images"  # lu seulement (images déposées à la main)

SOURCES = [
    ("Open Beauty Facts", "https://world.openbeautyfacts.org/api/v2/product/{code}.json"),
    ("Open Food Facts", "https://world.openfoodfacts.org/api/v2/product/{code}.json"),
    ("Open Products Facts", "https://world.openproductsfacts.org/api/v2/product/{code}.json"),
]
CHAMPS = "product_name,product_name_fr,brands,image_front_url,image_url,selected_images"
HEADERS = {"User-Agent": "AffichesPharmacieBouton/1.0 (usage interne pharmacie)"}
# Les sites marchands refusent souvent les programmes : la recherche web se présente comme un navigateur ordinaire.
NAVIGATEUR = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/124.0 Safari/537.36"),
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.6",
}
EXTENSIONS = ("png", "jpg", "jpeg", "webp")
MAX_IMAGE_OCTETS = 8_000_000      # une image plus lourde est refusée
MAX_PAGE_OCTETS = 2_500_000       # une page plus lourde est lue jusqu'à cette taille seulement
MAX_PAGES = 18                    # pages ouvertes par étape de la recherche vérifiée
DELAI_ETAPE = 22                  # secondes accordées à l'ouverture des pages d'une étape
MIN_COTE_VERIFIE = 300            # produit plus petit (grand côté, en pixels, marges retirées) : non proposé
DELAI_AGRANDIR = 10               # secondes accordées à la recherche des versions en grand des meilleures photos
DOMAINES_IGNORES = ("google.", "facebook.", "instagram.", "pinterest.", "youtube.", "youtu.be", "tiktok.",
                    "twitter.", "x.com", "linkedin.", "reddit.", "amazon.", "ebay.", "aliexpress.", "leboncoin.",
                    "wikipedia.", "duckduckgo.", "bing.com")
# Confiance dans l'identité du produit montré par une photo, de la plus faible à la plus forte :
#   titre  : image du web dont le titre reprend le nom du produit (page non vérifiée) ;
#   nom    : page dont le nom correspond, sans le code ;
#   indice : image du web dont le titre ou l'adresse cite le code (page non vérifiée) ;
#   moyen  : page qui contient le code dans son texte ;  fort : code dans l'adresse, le titre ou les données produit ;
#   base   : photo des bases Open Facts, rangée sous ce code.
RANG_NIVEAU = {"titre": 0, "nom": 1, "indice": 2, "moyen": 3, "fort": 4, "base": 4}
NIVEAUX_VERIFIES = ("moyen", "fort", "base")  # le code du produit est confirmé
NOMBRE_PROPOSEES = 4  # photos montrées d'office (les autres sur demande)
IMAGE_A_IGNORER = re.compile(r"logo|sprite|favicon|placeholder|no-?image|spacer|\.svg|\.gif(\?|$)", re.I)
CODES_REFUS = (401, 403, 406, 429, 451, 503)  # réponses d'un site qui refuse les programmes : 2e essai « en navigateur »


def nettoyer_code(brut: str) -> str:
    return re.sub(r"\D", "", brut or "")


def vers_rgb_blanc(img: Image.Image) -> Image.Image:
    """Aplatit la transparence sur fond blanc."""
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        fond = Image.new("RGBA", img.size, (255, 255, 255, 255))
        fond.alpha_composite(img)
        return fond.convert("RGB")
    return img.convert("RGB")


def rogner_marges_blanches(img: Image.Image, tolerance: int = 245) -> Image.Image:
    gris = img.convert("L").point(lambda p: 255 if p < tolerance else 0)
    boite = gris.getbbox()
    if not boite:
        return img
    marge = int(max(img.size) * 0.01)
    x0, y0, x1, y1 = boite
    return img.crop((max(0, x0 - marge), max(0, y0 - marge),
                     min(img.width, x1 + marge), min(img.height, y1 + marge)))


def image_locale(code: str):
    for ext in EXTENSIONS:
        p = DOSSIER_IMAGES / f"{code}.{ext}"
        if p.exists():
            img = Image.open(p)
            img.load()
            return vers_rgb_blanc(img)
    return None


def visuel_historique(code: str):
    """Visuel principal de l'affiche enregistrée la plus récente pour ce code (déjà traité : nettoyé, net).
    Retourne (image ou None, date de l'affiche JJ/MM/AAAA). L'image porte img.info["origine"] = "historique"."""
    try:
        import historique
        for e in historique.lister():  # les plus récentes d'abord
            if nettoyer_code(e.get("code") or "") == code and e.get("a_visuel"):
                img = historique.visuel(e["id"])
                if img is not None:
                    img.info["origine"] = "historique"
                    return img, historique.date_creation(e)
    except Exception:
        pass
    return None, ""


# --------------------------------------------------------------------------- Téléchargements
def _url_publique(url: str) -> bool:
    """Adresse web ordinaire (http/https vers un site public) : refuse les adresses locales ou internes."""
    try:
        p = urlparse(url)
        hote = (p.hostname or "").lower()
    except ValueError:
        return False
    if p.scheme not in ("http", "https") or not hote:
        return False
    if hote == "localhost" or hote.endswith((".local", ".localhost", ".internal", ".lan")):
        return False
    try:
        return ipaddress.ip_address(hote).is_global
    except ValueError:
        return True  # nom de domaine


class _ErreurHTTP(Exception):
    """Réponse d'erreur d'un site (code HTTP), pour le journal de la recherche."""

    def __init__(self, code):
        super().__init__(f"HTTP {code}")
        self.code_http = code


def _refus_du_site(e: Exception) -> bool:
    """Le site a refusé la requête (ou coupé la connexion) : un 2e essai avec l'empreinte d'un vrai navigateur peut passer."""
    if isinstance(e, requests.exceptions.HTTPError):
        return getattr(e.response, "status_code", 0) in CODES_REFUS
    return isinstance(e, (requests.exceptions.ConnectionError, requests.exceptions.SSLError))


def _get_navigateur(url: str, entetes: dict, delai):
    """GET avec l'empreinte réseau d'un navigateur (module primp, installé avec ddgs) : beaucoup de sites refusent
    (HTTP 403) les programmes ordinaires mais acceptent un navigateur. Retourne la réponse primp (code < 400)."""
    import primp
    r = primp.Client(timeout=max(delai) if isinstance(delai, tuple) else delai, impersonate="random",
                     impersonate_os="random").get(url, headers={k: v for k, v in entetes.items()
                                                                if k.lower() != "user-agent"})
    if r.status_code >= 400:
        raise _ErreurHTTP(r.status_code)
    return r


def telecharger_octets(url: str, referer: str = "", max_octets: int = MAX_IMAGE_OCTETS, delai=(5, 20)) -> bytes:
    """Télécharge un fichier image (taille limitée). Lève une exception en cas d'échec."""
    if not _url_publique(url):
        raise ValueError("adresse non autorisée")
    entetes = dict(NAVIGATEUR)
    entetes["Accept"] = "image/png,image/jpeg,image/webp,image/*;q=0.8,*/*;q=0.5"
    if referer:
        entetes["Referer"] = referer
    try:
        with requests.get(url, headers=entetes, timeout=delai, stream=True) as r:
            r.raise_for_status()
            octets = bytearray()
            for bloc in r.iter_content(65536):
                octets += bloc
                if len(octets) > max_octets:
                    raise ValueError("image trop volumineuse")
        return bytes(octets)
    except Exception as e:
        if not _refus_du_site(e):
            raise
        octets = _get_navigateur(url, entetes, delai).content  # le site refusait le programme : 2e essai en navigateur
        if len(octets) > max_octets:
            raise ValueError("image trop volumineuse")
        return bytes(octets)


COTE_UTILE = 2600  # au-delà (pixels), l'image est réduite dès sa lecture : assez pour imprimer net, sans surcharger la mémoire
# Mémoire : l'hébergement en ligne accorde environ 1 Go ; au-delà, l'application redémarre (l'utilisateur est déconnecté).
# Pendant la recherche, les images sont téléchargées en parallèle, mais lues et jugées 2 à la fois au plus, sur une version
# réduite (COTE_ANALYSE) : une recherche de 55 grandes photos est ainsi passée d'environ 1 950 Mo à quelques centaines.
ANALYSES_SIMULTANEES = threading.BoundedSemaphore(2)
COTE_ANALYSE = 1600   # pixels (grand côté) de la version réduite servant à juger une photo
PHOTOS_GARDEES = 12   # propositions dont le fichier est gardé en mémoire (les autres sont retéléchargées si choisies)


def _limiter_arenes_memoire():
    """Linux : la mémoire libérée par les tâches parallèles reste réservée par « arène » (une par tâche) et n'est pas
    rendue au système ; on limite leur nombre à 2. Sans effet ailleurs (Windows, Mac)."""
    try:
        import ctypes
        libc = ctypes.CDLL("libc.so.6")
        libc.mallopt(-8, 2)  # M_ARENA_MAX
        return libc
    except Exception:
        return None


_LIBC = _limiter_arenes_memoire()


def rendre_memoire():
    """Rend au système la mémoire libérée (images examinées pendant une recherche)."""
    gc.collect()
    try:
        if _LIBC is not None:
            _LIBC.malloc_trim(0)
    except Exception:
        pass


def _ouvrir(octets: bytes) -> Image.Image:
    """Image lue depuis des octets ; une très grande photo (3000 px et plus) est décodée directement en plus petit."""
    img = Image.open(io.BytesIO(octets))
    if max(img.size) > COTE_UTILE:
        try:
            img.draft("RGB", (COTE_UTILE, COTE_UTILE))  # JPEG : décodage réduit, bien plus léger en mémoire
        except Exception:
            pass
    img.load()
    if max(img.size) > COTE_UTILE:
        img.thumbnail((COTE_UTILE, COTE_UTILE), Image.LANCZOS)
    return img


def image_depuis_octets(octets: bytes) -> Image.Image:
    img = _ouvrir(octets)
    try:
        img = ImageOps.exif_transpose(img)  # photo prise « couchée » : remise à l'endroit
    except Exception:
        pass
    return vers_rgb_blanc(img)


def telecharger_image(url: str, referer: str = "") -> Image.Image:
    return image_depuis_octets(telecharger_octets(url, referer=referer))


def obtenir_image(candidat: dict) -> Image.Image:
    """Image complète d'une proposition : celle déjà reçue pendant la recherche, sinon téléchargée (dans sa plus grande
    version disponible : voir version_grande)."""
    if candidat.get("octets"):
        return image_depuis_octets(candidat["octets"])
    img = telecharger_image(candidat["image"], referer=candidat.get("page", ""))
    try:
        mieux = version_grande(candidat["image"], img, referer=candidat.get("page", ""))
        if mieux:
            img = image_depuis_octets(mieux["octets"])
    except Exception:
        pass
    return img


# --------------------------------------------------------------------------- Photo en grand et netteté réelle
# Les sites marchands montrent souvent une miniature (250 à 400 px) alors que la photo d'origine (1 000 à 3 000 px)
# est à la même adresse, sans les paramètres de taille, ou sous un autre nom de format. Relevé sur de vrais sites
# (10/10/2026) : site de marque 400 → 3 000 px en retirant « ?…&height=400 » ; Magento 265 → 1 000 px en retirant
# « ?width=265… » ; PrestaShop « home_default » 250 px / « product_main_2x » 1 440 px ; « /img/product/400/ » →
# « /800/ ». Attention : certains sites agrandissent sur demande (« /resize/2000x2000/ » d'une photo de 800 px) :
# une version n'est gardée que si elle montre la même photo ET qu'elle est réellement plus détaillée.
_PARAMS_TAILLE = {"w", "width", "h", "height", "sw", "sh", "wid", "hei", "size", "resize", "fit", "canvas", "t", "dpr",
                  "quality", "q", "qlt", "optimize", "bg-color", "bg", "crop", "fm", "fmt", "auto", "mode", "scale",
                  "maxwidth", "maxheight", "max-w", "max-h", "imwidth", "imheight", "resmode", "op_sharpen", "rect",
                  "im", "impolicy", "format", "trim", "pad", "dw", "dh", "ws", "hs", "s"}
_EXT = r"(?=\.(?:jpe?g|png|webp)$)"
_FORMATS_PRESTASHOP = ("product_main_2x", "large_default", "thickbox_default")
MAX_VARIANTES = 5
GAIN_MINI = 1.6  # une version n'est gardée que si ses détails réels sont au moins 1,6 fois plus fins (voir plus bas)


def variantes_grandes(url: str) -> list:
    """Adresses où la même photo existe peut-être en plus grand (de la plus probable à la moins probable)."""
    try:
        p = urlparse(url)
    except ValueError:
        return []
    chemin, requete = p.path, p.query
    base = f"{p.scheme}://{p.netloc}"
    res = []

    def ajouter(ch, req=""):
        u = base + ch + (("?" + req) if req else "")
        if u != url and u not in res:
            res.append(u)

    # 1. paramètres de taille dans l'adresse (?width=265&height=265…) : sans eux, la photo d'origine
    if requete:
        from urllib.parse import parse_qsl, urlencode
        params = parse_qsl(requete, keep_blank_values=True)
        utiles = [(k, v) for k, v in params if k.lower() not in _PARAMS_TAILLE]
        if len(utiles) < len(params):
            if utiles:
                ajouter(chemin, urlencode(utiles))
            ajouter(chemin)
    # 2. formats nommés dans le chemin
    hote = p.netloc.lower()
    if re.search(r"open(beauty|food|products|petfood)facts", hote):  # Open Facts : « .400.jpg » → « .full.jpg »
        if re.search(r"\.\d{2,3}\.jpg$", chemin):
            ajouter(re.sub(r"\.\d{2,3}\.jpg$", ".full.jpg", chemin))
    if re.search(r"-\d{2,4}x\d{2,4}" + _EXT, chemin, re.I):  # WordPress : « -300x300.jpg »
        ajouter(re.sub(r"-\d{2,4}x\d{2,4}" + _EXT, "", chemin, flags=re.I))
    if "/cdn/shop/" in chemin or "shopify" in hote:  # Shopify : « _600x.jpg », « _grande.jpg »
        nouveau = re.sub(r"_(?:\d{2,4}x\d{0,4}|x\d{2,4}|pico|icon|thumb|small|compact|medium|large|grande)(?:@\dx)?"
                         + _EXT, "", chemin, flags=re.I)
        ajouter(nouveau)
    if "/media/catalog/product/cache/" in chemin:  # Magento : copie réduite en cache → photo d'origine
        ajouter(re.sub(r"/media/catalog/product/cache/(?:.*?/)?[0-9a-f]{32}/", "/media/catalog/product/", chemin))
    if re.search(r"/resize/\d+x\d+/", chemin):  # « /resize/800x800/media/… » → « /media/… »
        ajouter(re.sub(r"/resize/\d+x\d+/", "/", chemin, count=1))
    if "/upload/" in chemin and re.search(r"/upload/(?:[a-z]{1,2}_[^/]+)/", chemin):  # Cloudinary : transformations
        ajouter(re.sub(r"/upload/(?:[a-z]{1,2}_[^/]+/)+", "/upload/", chemin, count=1))
    m = re.search(r"/(\d+)-([a-z][a-z0-9_]*)/([^/]+)$", chemin)  # PrestaShop : « /34110-home_default/nom.jpg »
    if m and re.search(r"default|main|home|small|medium|cart|thumb|large", m.group(2)):
        for fmt in _FORMATS_PRESTASHOP:
            if fmt != m.group(2):
                ajouter(chemin[:m.start()] + f"/{m.group(1)}-{fmt}/{m.group(3)}")
    m = re.search(r"/(?:products?|img|images?|thumbs?|photos?|visuels?)/(\d{2,3})/", chemin, re.I)  # « /img/product/400/ »
    if m and 60 <= int(m.group(1)) <= 700 and "facts" not in hote:  # (Open Facts : chiffres du code, pas une taille)
        ajouter(chemin[:m.start(1)] + str(int(m.group(1)) * 2) + chemin[m.end(1):], requete)
    return res[:MAX_VARIANTES]


def resolution_effective(img: Image.Image) -> int:
    """Taille réelle des détails d'une image (grand côté, en pixels). Une miniature agrandie (photo de 300 px servie
    en 1 200 px) est floue : sa taille affichée est grande, mais sa résolution effective reste d'environ 300 px.
    Méthode : on réduit l'image (facteur f) puis on la ré-agrandit, et on compare ce qui se perd à ce qui se perd
    avec une réduction deux fois plus forte. Dans une image nette, une petite réduction fait déjà perdre une part
    notable des détails (rapport de 0,27 à 0,31 relevé sur des images nettes) ; dans une image agrandie, presque rien
    (0,11 à 0,15) tant que f reste au-dessus de sa vraie taille. Étalonné le 10/10/2026 sur des images de synthèse
    nettes, floues et agrandies ×2 à ×4 : images nettes reconnues comme telles ; agrandies, vraie taille retrouvée à
    environ 25 % près (jusqu'à 2,5 fois plus pour un dessin très simple agrandi ×7) : assez pour distinguer une
    photo d'origine d'une miniature agrandie."""
    from PIL import ImageChops, ImageStat
    g = img.convert("L")
    grand = max(g.size)
    if grand < 32:
        return grand
    if grand > 1000:
        g = g.resize((max(1, round(g.width * 1000 / grand)), max(1, round(g.height * 1000 / grand))), Image.BILINEAR)
    w, h = g.size

    def perte(f):
        petit = g.resize((max(2, round(w * f)), max(2, round(h * f))), Image.LANCZOS)
        return ImageStat.Stat(ImageChops.difference(g, petit.resize((w, h), Image.BICUBIC))).mean[0]

    if perte(0.1) < 0.5:
        return round(grand * 0.1)  # image presque unie : aucun détail à mesurer
    for f in (0.9, 0.8, 0.7, 0.6, 0.5, 0.42, 0.35, 0.3, 0.25, 0.2):
        if perte(f) >= SEUIL_DETAIL * perte(f / 2):
            return grand if f >= 0.9 else round(grand * f)  # premier niveau où la réduction se voit : vraie taille
    return round(grand * 0.2)


SEUIL_DETAIL = 0.25  # voir resolution_effective


def version_grande(url: str, img: Image.Image, referer: str = "", delai=(3, 8)):
    """Cherche une version plus grande et réellement plus détaillée de la même photo (voir variantes_grandes).
    Retourne {'url', 'octets', 'img'} (img : produit, marges blanches retirées), ou None."""
    actuel = rogner_marges_blanches(vers_rgb_blanc(img))
    if max(actuel.size) >= 1800:
        return None  # déjà grande
    eff_ref = resolution_effective(actuel)
    emp_ref, coul_ref = _empreinte(actuel), _empreinte_couleur(actuel)
    meilleur = None
    for v in variantes_grandes(url):
        try:
            octets = telecharger_octets(v, referer=referer, delai=delai)
            with ANALYSES_SIMULTANEES:
                produit = rogner_marges_blanches(vers_rgb_blanc(_ouvrir(octets)))
        except Exception:
            continue
        if (max(produit.size) < max(actuel.size) * 1.2 or not _meme_image(emp_ref, _empreinte(produit))
                or not _meme_image(coul_ref, _empreinte_couleur(produit), 10.0)):
            continue  # pas la même photo (autre produit, autre vue, autre teinte)
        eff = resolution_effective(produit)
        if eff >= eff_ref * GAIN_MINI and (meilleur is None or eff > meilleur["eff"]):
            meilleur = {"url": v, "octets": octets, "img": produit, "eff": eff}
            if eff >= 1500:
                break
    return meilleur


def _url_de_collage(url: str) -> str:
    """Adresse collée : un lien « Google Images » (…/imgres?imgurl=…) donne l'adresse de la photo elle-même."""
    try:
        p = urlparse(url)
        if "google." in p.netloc and p.path.startswith("/imgres"):
            from urllib.parse import parse_qs
            vraie = (parse_qs(p.query).get("imgurl") or [""])[0]
            if vraie:
                return vraie
    except ValueError:
        pass
    return url


def image_depuis_adresse(url: str) -> Image.Image:
    """Image depuis une adresse collée : adresse d'une image, lien Google Images, ou adresse d'une page produit
    (la photo principale de la page est prise). La plus grande version disponible est gardée."""
    url = _url_de_collage(url.strip())
    if not _url_publique(url):
        raise ValueError("adresse non autorisée")
    try:
        octets = telecharger_octets(url)
        img = image_depuis_octets(octets)
    except Exception as e:
        # pas une image : peut-être la page d'un produit (on prend sa photo principale)
        try:
            html, url = _telecharger_page(url)
        except Exception:
            raise e
        lecteur = _LecteurPage()
        try:
            lecteur.feed(html)
        except Exception:
            pass
        noeuds = []
        for bloc in lecteur.blocs_ld:
            try:
                _aplatir_ld(json.loads(bloc, strict=False), noeuds)
            except ValueError:
                continue
        adresses = []
        for n in noeuds:
            if _est_produit(n):
                adresses += _images_ld(n.get("image"))
        adresses += [c for k, c in lecteur.metas if k in ("og:image", "og:image:secure_url", "twitter:image")]
        adresses += lecteur.images_liees
        for a in adresses:
            a = urljoin(url, (a or "").strip())
            if not a or IMAGE_A_IGNORER.search(a):
                continue
            try:
                img = telecharger_image(a, referer=url)
                url = a
                break
            except Exception:
                continue
        else:
            raise ValueError("aucune photo trouvée à cette adresse")
    try:
        mieux = version_grande(url, img)
        if mieux:
            img = image_depuis_octets(mieux["octets"])
    except Exception:
        pass
    return img


def image_depuis_collage(valeur: dict) -> Image.Image:
    """Image reçue du composant « coller une image » : fichier (données base64), adresse d'une image, lien Google Images
    ou adresse d'une page produit."""
    if not isinstance(valeur, dict):
        raise ValueError("rien reçu")
    donnees = valeur.get("donnees")
    if donnees:
        if donnees.startswith("data:") and "," in donnees[:200]:
            donnees = donnees.split(",", 1)[1]
        octets = base64.b64decode(donnees)
        if len(octets) > MAX_IMAGE_OCTETS:
            raise ValueError("image trop volumineuse")
        img = image_depuis_octets(octets)
        source = str(valeur.get("source") or "").strip()  # adresse d'origine de l'image glissée, si le navigateur la donne
        if source and _url_publique(source):
            try:
                mieux = version_grande(source, img)
                if mieux:
                    img = image_depuis_octets(mieux["octets"])
            except Exception:
                pass
        return img
    if valeur.get("url"):
        return image_depuis_adresse(str(valeur["url"]))
    raise ValueError("aucune image dans ce qui a été collé")


def _url_image(prod: dict) -> str:
    url = prod.get("image_front_url") or prod.get("image_url")
    if url:
        return url
    # repli : n'importe quelle image « front » sélectionnée
    front = (prod.get("selected_images") or {}).get("front", {}).get("display", {})
    return next(iter(front.values()), "") if front else ""


def rechercher(code: str):
    """Retourne (image PIL ou None, marque, détail, journal : liste de lignes lisibles)."""
    code = nettoyer_code(code)
    journal = []
    if len(code) not in (8, 12, 13):
        return None, "", "", [f"Code invalide ({len(code)} chiffres) : saisir un CIP13 ou un EAN de 13 chiffres."]

    img = image_locale(code)
    if img is not None:
        journal.append("Visuel déposé dans le dossier images.")
    else:
        img, date_affiche = visuel_historique(code)
        if img is not None:
            journal.append(f"Visuel repris de l'affiche enregistrée le {date_affiche} (historique).")
    marque, detail = "", ""

    def interroger(modele):  # les trois bases sont interrogées en même temps (avant : l'une après l'autre)
        try:
            return requests.get(modele.format(code=code), params={"fields": CHAMPS}, headers=HEADERS, timeout=(4, 10))
        except Exception as e:
            return e

    with ThreadPoolExecutor(max_workers=len(SOURCES)) as ex:
        reponses = list(ex.map(interroger, [modele for _, modele in SOURCES]))
    for (source, _modele), r in zip(SOURCES, reponses):
        if isinstance(r, Exception):
            e = r
            journal.append(f"{source} : connexion impossible ({type(e).__name__} : {str(e)[:120]}).")
            continue
        if r.status_code == 404:
            journal.append(f"{source} : produit absent de la base.")
            continue
        if r.status_code != 200:
            journal.append(f"{source} : réponse inattendue (HTTP {r.status_code}).")
            continue
        try:
            data = r.json()
        except ValueError:
            journal.append(f"{source} : réponse illisible.")
            continue
        if data.get("status") != 1:
            journal.append(f"{source} : produit absent de la base.")
            continue
        prod = data.get("product", {})
        if not marque and not detail:
            marque = (prod.get("brands") or "").split(",")[0].strip()
            libelle = (prod.get("product_name_fr") or prod.get("product_name") or "").strip()
            mots_m = marque.split()
            mots_l = libelle.split()
            if mots_m and [x.lower() for x in mots_l[:len(mots_m)]] == [x.lower() for x in mots_m]:
                libelle = " ".join(mots_l[len(mots_m):]).lstrip("-–—:, ")  # la marque n'est pas répétée dans le détail
            detail = libelle
        if img is not None:
            journal.append(f"{source} : fiche trouvée (nom récupéré).")
            continue
        url = _url_image(prod)
        if not url:
            journal.append(f"{source} : fiche trouvée, mais sans photo.")
            continue
        try:
            img = telecharger_image(url)
            url_finale = url
            try:  # la base donne une version réduite (400 px) : la photo d'origine est demandée
                mieux = version_grande(url, img)
                if mieux:
                    img = image_depuis_octets(mieux["octets"])
                    url_finale = mieux["url"]
            except Exception:
                pass
            img = rogner_marges_blanches(img)
            img.info["source"], img.info["url"] = source, url_finale  # pour la mise en concurrence (candidat_base)
            journal.append(f"{source} : visuel obtenu ({max(img.size)} px).")
        except Exception as e:
            journal.append(f"{source} : téléchargement du visuel impossible ({type(e).__name__}).")

    if img is None:
        journal.append("Aucun visuel dans les bases publiques : recherche sur les sites marchands, collage ou import manuel.")
    return img, marque, detail, journal


def analyser_image(img: Image.Image) -> dict:
    """Évalue si une image ressemble à un visuel « studio » (fond blanc uni, comme sur les sites marchands).
    Retourne {'blanc': part de bordure blanche (0-1), 'studio': bool, 'cote_min': pixels}."""
    rgb = img.convert("RGB")
    cote_min = min(rgb.size)
    petit = rgb.copy()
    petit.thumbnail((200, 200))
    w, h = petit.size
    m = max(2, int(min(w, h) * 0.05))
    px = petit.load()
    total = blancs = 0
    for y in range(h):
        for x in range(w):
            if x < m or x >= w - m or y < m or y >= h - m:
                total += 1
                r, g, b = px[x, y]
                if r >= 240 and g >= 240 and b >= 240:
                    blancs += 1
    part = blancs / max(1, total)
    return {"blanc": part, "studio": part >= 0.90, "cote_min": cote_min}


def produit_seul(img: Image.Image) -> dict:
    """Le produit est-il seul sur la photo, sans « parasites » ? On isole ce qui se détache du fond blanc (image
    réduite à 200 px, petits trous refermés) et on compte les objets :
      objets   : objets importants (au moins 6 % de la surface non blanche) : 1 = produit seul ; 2 = produit et sa
                 boîte, ou deux produits ; 3 et plus = lot, gamme, mise en scène ;
      pastilles: petits éléments colorés détachés du produit (pastille « promo », « -30 % », étiquette de prix) ;
      seul     : note de 0 à 1 (1 = produit seul, sans pastille).
    Une photo sans fond blanc (mise en scène, produit tenu à la main) n'est pas analysable ainsi : seul = 0,5
    (c'est la note de fond blanc qui la pénalise). Sans OpenCV, seul = 1 (aucune pénalité)."""
    try:
        import cv2
        import numpy as np
    except Exception:
        return {"objets": 1, "pastilles": 0, "seul": 1.0}
    petit = img.convert("RGB").copy()
    petit.thumbnail((200, 200))
    a = np.asarray(petit, dtype=np.int16)
    mini, maxi = a.min(axis=2), a.max(axis=2)
    masque = ((mini < 232) | (maxi - mini > 28)).astype(np.uint8)  # ni blanc ni gris très clair
    total = int(masque.sum())
    if total < 0.01 * masque.size:
        return {"objets": 0, "pastilles": 0, "seul": 0.0}  # image presque vide
    if total > 0.85 * masque.size:
        return {"objets": 1, "pastilles": 0, "seul": 0.5}  # pas de fond blanc : non analysable
    masque = cv2.morphologyEx(masque, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))  # étiquette blanche, reflets
    n, _etiq, stats, _ = cv2.connectedComponentsWithStats(masque, connectivity=8)
    aires = sorted((int(stats[i, cv2.CC_STAT_AREA]), i) for i in range(1, n))
    aire_totale = sum(x for x, _ in aires) or 1
    objets = [i for x, i in aires if x >= 0.06 * aire_totale]
    pastilles = 0
    sat = (maxi - mini)
    for x, i in aires:
        if 0.004 * aire_totale <= x < 0.06 * aire_totale:
            zone = _etiq == i
            if float(sat[zone].mean()) > 60:  # petit élément très coloré, détaché du produit
                pastilles += 1
    nb = len(objets)
    seul = 1.0 if nb == 1 else 0.6 if nb == 2 else 0.25
    seul = max(0.0, seul - 0.2 * min(pastilles, 3))
    return {"objets": nb, "pastilles": pastilles, "seul": seul}


def _mots_utiles(texte: str):
    t = unicodedata.normalize("NFD", (texte or "").lower())
    t = "".join(ch for ch in t if not unicodedata.combining(ch))
    return [m for m in re.split(r"[^a-z0-9]+", t) if len(m) >= 4 and not m.isdigit()]


def _site(url: str) -> str:
    h = urlparse(url).netloc.lower()
    return h[4:] if h.startswith("www.") else h


# --------------------------------------------------------------------------- Moteurs de recherche
def _detail_erreur(e: Exception) -> str:
    """Nature d'un incident, lisible dans le journal : type d'erreur et début du message."""
    texte = " ".join(str(e).split())
    return type(e).__name__ + (f" ({texte[:90]})" if texte else "")


# Moteurs de pages interrogés par ddgs. Le réglage « auto » de ddgs commence toujours par Wikipédia et Grokipedia
# (inutiles pour un code-barres) et tire les autres au hasard : on les désigne donc nous-mêmes. Startpage donne les
# résultats de Google, très bons pour les codes-barres ; Brave a son propre index ; DuckDuckGo et Yahoo, ceux de Bing.
MOTEURS_TEXTE = "startpage,brave,duckduckgo,yahoo"


def _ddgs(methode, requete, **options):
    """Une recherche (« text » ou « images ») par les moteurs du module ddgs ; un 2e essai en cas d'échec."""
    from ddgs import DDGS
    if methode == "text":
        options.setdefault("backend", MOTEURS_TEXTE)
    erreur = None
    for essai in range(2):
        try:
            return getattr(DDGS(timeout=8), methode)(requete, **options) or []
        except Exception as e:
            erreur = e
            if "No results" in str(e):
                break  # réponse vide : inutile d'insister
            time.sleep(0.6 + essai)
    raise erreur


def _texte_bing(requete):
    """Recherche de pages par Bing, directement (moteur fourni avec ddgs mais désactivé par défaut). Bing répond
    très bien aux codes-barres : il est interrogé pour chaque recherche, en plus des moteurs de ddgs."""
    from ddgs.engines.bing import Bing
    res = Bing(timeout=8).search(requete, region="fr-fr")
    if not res:
        raise ValueError("aucun résultat ou réponse refusée")
    return [{"title": r.title, "href": r.href, "body": r.body} for r in res]


def _images_bing(requete):
    """Recherche d'images par Bing Images, directement (moteur fourni avec ddgs mais désactivé par défaut) : un
    2e moteur d'images, interrogé en plus de celui de ddgs (DuckDuckGo), pour trouver davantage de photos."""
    from ddgs.engines.bing_images import BingImages
    res = BingImages(timeout=8).search(requete, region="fr-fr", max_results=35)
    if not res:
        raise ValueError("aucun résultat ou réponse refusée")
    return [{"title": r.title, "image": r.image, "thumbnail": r.thumbnail, "url": r.url, "width": r.width,
             "height": r.height, "moteur": "bing"} for r in res]


def _recherches(methode, requetes, bilan=None, **options):
    """Plusieurs recherches, 3 à la fois. Chaque recherche interroge deux sources en parallèle et réunit leurs
    résultats : pour les pages, les moteurs de ddgs (Startpage, Brave, DuckDuckGo, Yahoo) et Bing directement ;
    pour les images, DuckDuckGo (par ddgs) et Bing Images directement. Ainsi, une source refusée par l'hébergeur
    (adresses bloquées, limite de requêtes) ne fait pas échouer la recherche.
    Retourne (liste de résultats par requête, incidents lisibles).
    bilan : dict facultatif, complété pour le journal : nombre de résultats et d'échecs de chaque source."""
    try:
        importlib.import_module("ddgs")
    except Exception:
        return [], ["module de recherche web non installé (ddgs)"]
    erreurs = []
    bilan = bilan if bilan is not None else {}
    nom_ddgs, nom_bing = ("moteurs ddgs", "Bing") if methode == "text" else ("DuckDuckGo Images", "Bing Images")
    for nom_source in (nom_ddgs, nom_bing):
        bilan.setdefault(nom_source, {"resultats": 0, "echecs": 0, "recherches": 0})

    def source(nom_source, fonction, req):
        bilan[nom_source]["recherches"] += 1
        try:
            res = fonction(req)
            bilan[nom_source]["resultats"] += len(res)
            return res, ""
        except Exception as e:
            bilan[nom_source]["echecs"] += 1
            return [], f"{nom_source} {_detail_erreur(e)}"

    def une(req):
        if methode == "text":
            f_ddgs, f_bing = (lambda r: _ddgs("text", r, **options)), _texte_bing
        else:
            f_ddgs, f_bing = (lambda r: _ddgs("images", r, **options)), _images_bing
        with ThreadPoolExecutor(max_workers=2) as ex:
            a_ = ex.submit(source, nom_ddgs, f_ddgs, req)
            b_ = ex.submit(source, nom_bing, f_bing, req)
            (res_a, err_a), (res_b, err_b) = a_.result(), b_.result()
        res = res_a + res_b
        if not res:
            erreurs.append(f"« {req[:30]} » — " + " ; ".join(x for x in (err_a, err_b) if x))
        return res

    with ThreadPoolExecutor(max_workers=3) as ex:
        lots = list(ex.map(une, list(dict.fromkeys(r for r in requetes if r.strip()))))
    return lots, erreurs


def resume_moteurs(bilan) -> str:
    """Bilan des sources de recherche, pour le journal (« Bing : 54 résultats ; moteurs ddgs : refusé 5 fois »)."""
    morceaux = []
    for nom_source, b in bilan.items():
        if not b["recherches"]:
            continue
        if b["resultats"]:
            morceaux.append(f"{nom_source} {b['resultats']} résultats"
                            + (f" ({b['echecs']} échec(s) sur {b['recherches']})" if b["echecs"] else ""))
        else:
            morceaux.append(f"{nom_source} aucun résultat ({b['echecs']} échec(s) sur {b['recherches']})")
    return " · ".join(morceaux)


def moteurs_muets(bilan) -> bool:
    """Vrai si aucune source de recherche n'a rien renvoyé et qu'il y a eu des échecs : la recherche n'a pas pu
    se faire (accès refusé à l'hébergeur, limite de requêtes), ce qui ne veut pas dire que le produit est absent."""
    faites = [b for b in bilan.values() if b["recherches"]]
    return bool(faites) and all(b["resultats"] == 0 for b in faites) and any(b["echecs"] for b in faites)


# --------------------------------------------------------------------------- Google Images (SerpApi, facultatif)
# Si le réglage SERPAPI_KEY (secret) est défini, la 1re requête d'images (en pratique le code CIP/EAN seul) est aussi
# envoyée à Google Images par SerpApi. Offre gratuite : 250 recherches par mois (vérifié le 11/12/2026 sur
# serpapi.com/pricing). Pour l'épargner : résultats gardés 30 jours sur le disque, communs à toutes les pharmacies
# (un même produit n'est cherché qu'une fois), et plafond mensuel GOOGLE_PLAFOND (réglage SERPAPI_PLAFOND).
DOSSIER_GOOGLE = DONNEES / "cache_google"
BEAUTE_GOOGLE = 60  # note minimale d'une photo Google pour arrêter la recherche là (fond blanc, nette, produit seul)
GOOGLE_DUREE_CACHE = 30 * 24 * 3600
_verrou_google = threading.Lock()


def google_active() -> bool:
    from chemins import reglage
    return bool(reglage("SERPAPI_KEY"))


def _google_plafond() -> int:
    from chemins import reglage
    try:
        return int(reglage("SERPAPI_PLAFOND", "240"))
    except ValueError:
        return 240


def _google_compteur(ajout: int = 0) -> int:
    """Recherches Google envoyées ce mois-ci par cette application (compteur sur le disque)."""
    mois = time.strftime("%Y-%m")
    f = DOSSIER_GOOGLE / "compteur.json"
    with _verrou_google:
        try:
            c = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            c = {}
        n = int(c.get(mois, 0)) + ajout
        if ajout:
            DOSSIER_GOOGLE.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps({mois: n}), encoding="utf-8")
        return n


def _images_google(requete):
    """Recherche Google Images par SerpApi (résultats au format de _images_bing). Lève une erreur si indisponible."""
    from chemins import reglage
    import hashlib
    cle = reglage("SERPAPI_KEY")
    if not cle:
        raise ValueError("réglage SERPAPI_KEY absent")
    fichier = DOSSIER_GOOGLE / (hashlib.sha1(requete.strip().lower().encode("utf-8")).hexdigest() + ".json")
    try:
        if time.time() - fichier.stat().st_mtime < GOOGLE_DUREE_CACHE:
            return json.loads(fichier.read_text(encoding="utf-8"))
    except Exception:
        pass
    if _google_compteur() >= _google_plafond():
        raise ValueError("quota mensuel de recherches Google atteint")
    r = requests.get("https://serpapi.com/search.json", timeout=(5, 25),
                     params={"engine": "google_images", "q": requete, "gl": "fr", "hl": "fr", "api_key": cle})
    _google_compteur(1)
    if r.status_code != 200:
        raise ValueError(f"SerpApi HTTP {r.status_code}")
    data = r.json()
    if data.get("error") and not data.get("images_results"):
        raise ValueError(str(data["error"])[:120])
    res = [{"title": x.get("title", ""), "image": x.get("original"), "thumbnail": x.get("thumbnail", ""),
            "url": x.get("link", ""), "width": x.get("original_width"), "height": x.get("original_height"),
            "moteur": "google"} for x in (data.get("images_results") or [])[:30] if x.get("original")]
    try:
        DOSSIER_GOOGLE.mkdir(parents=True, exist_ok=True)
        fichier.write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return res


def images_web(requetes, bilan=None):
    """Résultats bruts d'une recherche d'images (sans doublon). Retourne (résultats, erreurs).
    Google Images (SerpApi), s'il est configuré, est interrogé pour la 1re requête seulement, en même temps que les
    autres moteurs ; ses résultats passent en premier."""
    requetes = [r for r in requetes if r and r.strip()]
    f_google = None
    ex_google = None
    if requetes and google_active():
        ex_google = ThreadPoolExecutor(max_workers=1)
        f_google = ex_google.submit(_images_google, requetes[0])
    lots, erreurs = _recherches("images", requetes, bilan=bilan, region="fr-fr", max_results=25)
    if f_google is not None:
        source = "Google Images"
        if bilan is not None:
            bilan.setdefault(source, {"resultats": 0, "echecs": 0, "recherches": 0})
            bilan[source]["recherches"] += 1
        try:
            res_google = f_google.result()
            lots = [res_google] + lots
            if bilan is not None:
                bilan[source]["resultats"] += len(res_google)
        except Exception as e:
            erreurs.append(f"{source} {_detail_erreur(e)}")
            if bilan is not None:
                bilan[source]["echecs"] += 1
        ex_google.shutdown(wait=False)
    vus, bruts = set(), []
    for lot in lots:
        for r in lot:
            u = r.get("image")
            if u and u not in vus:
                vus.add(u)
                bruts.append(r)
    return bruts, erreurs


# --------------------------------------------------------------------------- Images du web (code non vérifié sur la page)
ACCORD_TITRE_MIN = 0.66  # part des mots du nom du produit à retrouver dans le titre d'une image (2 mots au moins)


def _texte_resultat(r: dict) -> str:
    """Ce qu'un résultat d'images dit de lui-même : titre, adresse de la page, adresse de l'image."""
    return " ".join([r.get("title") or "", unquote(r.get("url") or ""), unquote(r.get("image") or "")])


def propositions_web(requetes, nom: str = "", nombre: int = 8, taille_min: int = 350, bruts=None, code: str = ""):
    """Propositions d'images issues d'une recherche d'images web. Une image n'est gardée que si elle a un rapport
    avec le produit :
      niveau « indice » : le code figure dans son titre ou dans l'adresse de son image ou de sa page ;
      niveau « titre »  : son titre contient les mots du nom du produit (2 mots au moins, 2/3 d'entre eux).
    Toutes les autres, sans rapport avec le produit (une recherche sur un simple numéro en renvoie beaucoup),
    sont écartées. Le code n'est PAS vérifié sur la page : à valider visuellement par l'utilisateur.
    Classement : indice d'abord, puis ressemblance à un visuel de site marchand (fond blanc uni, haute résolution,
    titre proche du nom).
    bruts : résultats d'une recherche d'images déjà faite (sinon la recherche est lancée avec requetes).
    Retourne (liste de dicts, message si la liste est vide)."""
    erreur = ""
    if bruts is None:
        if isinstance(requetes, str):
            requetes = [requetes]
        bruts, erreurs = images_web(requetes)
        if erreurs and not bruts:
            erreur = f"Recherche web indisponible ({erreurs[0]})."
    motif = _motif_code(nettoyer_code(code)) if nettoyer_code(code) else None
    mots = sorted(set(_mots_utiles(nom)))
    vus, candidats, ecartees = set(), [], 0
    for r in bruts:
        url = r.get("image")
        if not url or url in vus:
            continue
        vus.add(url)
        texte = _texte_resultat(r)
        cite_code = bool(motif and motif.search(texte))
        accord = 0.0
        if len(mots) >= 2:
            presents = set(_mots_utiles(texte))
            accord = sum(1 for m in mots if m in presents) / len(mots)
        if not cite_code and accord < ACCORD_TITRE_MIN:
            ecartees += 1
            continue
        try:
            w, h = int(r.get("width") or 0), int(r.get("height") or 0)
        except (TypeError, ValueError):
            w = h = 0
        if w and h and min(w, h) < taille_min:
            continue
        candidats.append({"miniature": r.get("thumbnail") or url, "image": url, "titre": r.get("title", ""),
                          "site": _site(r.get("url") or url), "page": r.get("url") or "",
                          "largeur": w, "hauteur": h, "verifie": False,
                          "niveau": "indice" if cite_code else "titre", "accord": accord})
    candidats = candidats[:24]

    def evaluer(c):
        try:
            r = requests.get(c["miniature"], headers=HEADERS, timeout=8)
            r.raise_for_status()
            a = analyser_image(Image.open(io.BytesIO(r.content)))
        except Exception:
            a = {"blanc": 0.0, "studio": False, "cote_min": 0}
        c["blanc"], c["studio"] = a["blanc"], a["studio"]
        return c

    if candidats:
        with ThreadPoolExecutor(max_workers=8) as ex:
            candidats = list(ex.map(evaluer, candidats))
    for c in candidats:
        resolution = min(1.0, min(c["largeur"] or 400, c["hauteur"] or 400) / 800)
        c["score"] = 100 * c["blanc"] + 40 * resolution + 30 * c["accord"] + (60 if c["niveau"] == "indice" else 0)
    candidats.sort(key=lambda c: -c["score"])
    sortie = candidats[:nombre]
    if sortie:
        return sortie, ""
    if erreur:
        return [], erreur
    if ecartees:
        return [], (f"{ecartees} images trouvées, toutes sans rapport avec le produit (ni le code ni le nom dans le "
                    "titre) : écartées.")
    return [], "Aucune proposition suffisamment grande trouvée."


# --------------------------------------------------------------------------- Recherche vérifiée par le code
class _LecteurPage(HTMLParser):
    """Lit les informations utiles d'une page produit : balises meta, données structurées (JSON-LD), images."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.metas = []            # (nom ou propriété en minuscules, contenu)
        self.images_liees = []     # <link rel="image_src"> et éléments itemprop="image"
        self.blocs_ld = []         # textes JSON-LD
        self.titre = ""
        self._ld = None
        self._titre = None

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "meta":
            cle = (a.get("property") or a.get("name") or a.get("itemprop") or "").lower()
            if cle and "content" in a:
                self.metas.append((cle, a["content"].strip()))
        elif tag == "link":
            if "image_src" in a.get("rel", "").lower() and a.get("href"):
                self.images_liees.append(a["href"])
        elif tag == "script":
            if "ld+json" in a.get("type", "").lower():
                self._ld = []
        elif tag == "title" and not self.titre:
            self._titre = []
        if a.get("itemprop", "").lower() == "image" and tag in ("img", "link", "a"):
            v = a.get("content") or a.get("src") or a.get("href") or a.get("data-src")
            if v:
                self.images_liees.append(v)

    def handle_data(self, data):
        if self._ld is not None:
            self._ld.append(data)
        elif self._titre is not None:
            self._titre.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self._ld is not None:
            self.blocs_ld.append("".join(self._ld))
            self._ld = None
        elif tag == "title" and self._titre is not None:
            self.titre = " ".join("".join(self._titre).split())
            self._titre = None


def _aplatir_ld(x, sortie):
    if isinstance(x, list):
        for y in x:
            _aplatir_ld(y, sortie)
    elif isinstance(x, dict):
        sortie.append(x)
        for y in x.values():
            if isinstance(y, (dict, list)):
                _aplatir_ld(y, sortie)


def _est_produit(noeud: dict) -> bool:
    t = noeud.get("@type")
    types = t if isinstance(t, list) else [t]
    return any(isinstance(x, str) and x.lower() in ("product", "productgroup", "individualproduct") for x in types)


def _images_ld(v):
    if isinstance(v, str):
        return [v]
    if isinstance(v, list):
        return [u for x in v for u in _images_ld(x)]
    if isinstance(v, dict):
        return _images_ld(v.get("url") or v.get("contentUrl") or v.get("@id") or "")
    return []


def _texte_ld(v) -> str:
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, dict):
        return _texte_ld(v.get("name") or "")
    if isinstance(v, list) and v:
        return _texte_ld(v[0])
    return ""


def _motif_code(code: str):
    # le code, éventuellement précédé d'un seul zéro (EAN-13 écrit sur 14 chiffres), sans autre chiffre accolé
    return re.compile(r"(?<!\d)0?" + re.escape(code) + r"(?!\d)")


def analyser_page(html: str, url: str, code: str, nom: str = ""):
    """Vérifie qu'une page parle bien du produit et en tire nom, marque et images.
    Retourne None si la page ne convient pas, sinon un dict :
      niveau : « fort » (le code figure dans l'adresse, le titre ou les données du produit),
               « moyen » (le code figure dans le texte de la page),
               « nom » (code absent, mais le nom du produit correspond : à vérifier) ;
      nom, marque, images (adresses complètes), occurrences."""
    motif = _motif_code(code)
    occurrences = len(motif.findall(html))
    code_dans_url = bool(motif.search(unquote(url)))
    lecteur = _LecteurPage()
    try:
        lecteur.feed(html)
    except Exception:
        pass
    noeuds = []
    for bloc in lecteur.blocs_ld:
        try:
            _aplatir_ld(json.loads(bloc, strict=False), noeuds)
        except ValueError:
            continue
    produits = [n for n in noeuds if _est_produit(n)]
    cibles = [n for n in produits if motif.search(json.dumps(n, ensure_ascii=False))]
    meta = {}
    for cle, contenu in lecteur.metas:
        meta.setdefault(cle, contenu)
    titre_page = meta.get("og:title") or lecteur.titre

    if occurrences or code_dans_url:
        fort = (code_dans_url or bool(cibles) or bool(motif.search(lecteur.titre))
                or any(motif.search(c) for _, c in lecteur.metas))
        if not fort and occurrences > 8:
            return None  # page de liste ou de catégorie : le code n'y est qu'un parmi d'autres
        niveau = "fort" if fort else "moyen"
        sources = cibles or (produits if len(produits) == 1 else [])
    else:
        mots = sorted(set(_mots_utiles(nom)))
        if not nom or len(mots) < 2:
            return None
        texte = " ".join(_mots_utiles(" ".join([titre_page, lecteur.titre] + [_texte_ld(n.get("name")) for n in produits])))
        accord = sum(1 for m in mots if m in texte.split()) / len(mots)
        if accord < 0.75 or not (len(produits) == 1 or meta.get("og:type", "").lower().startswith("product")):
            return None
        niveau, sources = "nom", produits if len(produits) == 1 else []

    images = []
    for n in sources:
        images += _images_ld(n.get("image"))
    for cle in ("og:image", "og:image:url", "og:image:secure_url", "twitter:image", "twitter:image:src"):
        images += [c for k, c in lecteur.metas if k == cle]
    images += lecteur.images_liees
    propres, vus = [], set()
    for u in images:
        u = (u or "").strip()
        if not u or u.startswith("data:"):
            continue
        u = urljoin(url, u)
        if urlparse(u).scheme not in ("http", "https") or IMAGE_A_IGNORER.search(u) or u in vus:
            continue
        vus.add(u)
        propres.append(u)

    nom_page = next((_texte_ld(n.get("name")) for n in sources if _texte_ld(n.get("name"))), "")
    if not nom_page:
        nom_page = meta.get("og:title", "")
    marque = next((_texte_ld(n.get("brand")) for n in sources if _texte_ld(n.get("brand"))), "")
    nom_page = " ".join(motif.sub("", nom_page).split()).strip(" -–—:|")
    return {"niveau": niveau, "nom": nom_page if 0 < len(nom_page) <= 140 else "",
            "marque": marque if len(marque) <= 40 else "", "images": propres, "occurrences": occurrences}


def _page_requests(url: str):
    entetes = dict(NAVIGATEUR)
    entetes["Accept"] = "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5"
    with requests.get(url, headers=entetes, timeout=(4, 8), stream=True) as r:
        r.raise_for_status()
        if not _url_publique(r.url):
            raise ValueError("adresse non autorisée")
        type_ = r.headers.get("content-type", "").lower()
        if type_ and "html" not in type_ and "xml" not in type_:
            raise ValueError("ce n'est pas une page web")
        octets = bytearray()
        for bloc in r.iter_content(65536):
            octets += bloc
            if len(octets) > MAX_PAGE_OCTETS:
                break
        try:
            texte = bytes(octets).decode("utf-8")
        except UnicodeDecodeError:
            texte = bytes(octets).decode(r.encoding if r.encoding and r.encoding.lower() != "iso-8859-1"
                                         else "latin-1", errors="replace")
        return texte, r.url


def _page_navigateur(url: str):
    """2e essai d'une page refusée : requête avec l'empreinte d'un navigateur (voir _get_navigateur)."""
    entetes = dict(NAVIGATEUR)
    entetes["Accept"] = "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5"
    r = _get_navigateur(url, entetes, 8)
    finale = str(getattr(r, "url", "") or url)
    if not _url_publique(finale):
        raise ValueError("adresse non autorisée")
    type_ = str((getattr(r, "headers", None) or {}).get("content-type", "")).lower()
    if type_ and "html" not in type_ and "xml" not in type_:
        raise ValueError("ce n'est pas une page web")
    return r.text[:MAX_PAGE_OCTETS], finale


def _telecharger_page(url: str, trace=None):
    """Télécharge une page web (taille limitée). Retourne (texte, adresse finale).
    Un site qui refuse le programme (HTTP 403, connexion coupée…) est réessayé « en navigateur » ; trace (liste)
    reçoit « navigateur » quand ce 2e essai a réussi."""
    if not _url_publique(url):
        raise ValueError("adresse non autorisée")
    try:
        return _page_requests(url)
    except Exception as e:
        if not _refus_du_site(e):
            raise
        resultat = _page_navigateur(url)
        if trace is not None:
            trace.append("navigateur")
        return resultat


def _motif_erreur(e: Exception) -> str:
    code = getattr(e, "code_http", None)
    if code:
        return f"HTTP {code} même en navigateur"
    reponse = getattr(e, "response", None)
    if reponse is not None:
        return f"HTTP {reponse.status_code}"
    return type(e).__name__


def _verifier_pages(urls, code, nom="", delai=DELAI_ETAPE):
    """Ouvre les pages en parallèle et garde celles qui parlent du produit.
    Retourne (pages confirmées : liste de dicts, bilan : {'refus': [...], 'sans_code': n, 'lentes': n,
    'navigateur': pages obtenues seulement au 2e essai « en navigateur »})."""
    bilan = {"refus": [], "sans_code": 0, "lentes": 0, "navigateur": 0}
    if not urls:
        return [], bilan

    def lire(url):
        trace = []
        try:
            html, finale = _telecharger_page(url, trace)
        except Exception as e:
            return ("refus", url, _motif_erreur(e))
        if trace:
            bilan["navigateur"] += 1
        info = analyser_page(html, finale, code, nom)
        if info is None:
            return ("sans_code", url, "")
        info["url"], info["site"] = finale, _site(finale)
        return ("ok", url, info)

    ex = ThreadPoolExecutor(max_workers=8)
    futures = [ex.submit(lire, u) for u in urls]
    faits, _ = wait(futures, timeout=delai)
    ex.shutdown(wait=False, cancel_futures=True)
    bilan["lentes"] = len(futures) - len(faits)
    pages = []
    for f in futures:
        if f not in faits:
            continue
        try:
            etat, url, valeur = f.result()
        except Exception:
            continue
        if etat == "ok":
            pages.append(valeur)
        elif etat == "refus":
            bilan["refus"].append(f"{_site(url)} ({valeur})")
        else:
            bilan["sans_code"] += 1
    return pages, bilan


def _cle_url(u: str):
    p = urlparse(u)
    return (p.netloc.lower(), p.path.rstrip("/"))


def _url_examinable(u: str) -> bool:
    """Page web ordinaire, hors réseaux sociaux, moteurs de recherche et fichiers."""
    p = urlparse(u or "")
    if p.scheme not in ("http", "https") or not p.netloc:
        return False
    if any(d in p.netloc.lower() for d in DOMAINES_IGNORES):
        return False
    return not re.search(r"\.(pdf|jpe?g|png|webp|gif)$", p.path, re.I)


def _urls_de_recherche(requetes, code, bilan=None):
    """Pages trouvées par les moteurs de recherche (texte), sans doublon.
    Retourne (adresses dont le résultat cite déjà le code, autres adresses, incidents lisibles,
    titres des résultats qui citent le code : le nom du produit s'y lit même si la page ne s'ouvre pas)."""
    lots, erreurs = _recherches("text", requetes, bilan=bilan, region="fr-fr", max_results=15)
    motif = _motif_code(code)
    vus, avec, sans, titres = set(), [], [], []
    for lot in lots:
        for r in lot:
            u = (r.get("href") or "").strip()
            if not _url_examinable(u) or _cle_url(u) in vus:
                continue
            vus.add(_cle_url(u))
            texte = " ".join([unquote(u), r.get("title") or "", r.get("body") or ""])
            if motif.search(texte):
                avec.append(u)
                if r.get("title"):
                    titres.append(r["title"])
            else:
                sans.append(u)
    return avec, sans, erreurs, titres


SEPARATEURS_TITRE = re.compile(r"\s+[|–—:•»]\s+|\s+-\s+")


def _nom_des_titres(titres, code):
    """Nom et marque du produit lus dans les titres de résultats de recherche qui citent le code
    (« Avène Cleanance Gel nettoyant 400 ml - Pharmacie X » : on garde la partie qui ressemble le plus aux autres)."""
    motif = _motif_code(code)
    noms = []
    for t in titres:
        for segment in SEPARATEURS_TITRE.split(t or ""):
            segment = " ".join(motif.sub("", segment).split()).strip(" -–—:|,;")
            if len(_mots_utiles(segment)) >= 2 and 8 <= len(segment) <= 100:
                noms.append(segment)
                break
    return _nom_consensus([{"nom": n, "marque": "", "niveau": "moyen"} for n in noms])


def _pages_des_images(bruts, code, mots_nom=(), hors_sujet=6):
    """Pages d'origine des résultats d'images ; celles dont le titre cite le code, puis le nom, en premier.
    Celles dont ni le titre ni l'adresse ne citent le code ou le nom (résultats sans rapport, fréquents quand la
    recherche porte sur un simple numéro) ne sont gardées qu'au nombre de hors_sujet."""
    motif = _motif_code(code)
    vus, notees = set(), []
    for r in bruts:
        u = (r.get("url") or "").strip()
        if not _url_examinable(u) or _cle_url(u) in vus:
            continue
        vus.add(_cle_url(u))
        titre = " ".join([unquote(u), r.get("title") or ""])
        mots_titre = _mots_utiles(titre)
        note = 2 if motif.search(titre) else (1 if mots_nom and any(m in mots_titre for m in mots_nom) else 0)
        notees.append((note, len(notees), u))
    classees = sorted(notees, key=lambda x: (-x[0], x[1]))
    pertinentes = [u for n, _, u in classees if n > 0]
    return pertinentes + [u for n, _, u in classees if n == 0][:hors_sujet]


def _empreinte(img: Image.Image):
    """Empreinte visuelle (24×24 niveaux de gris sur fond blanc carré) pour reconnaître une même photo
    trouvée sur plusieurs sites, quelle que soit sa taille."""
    cote = max(img.size)
    carre = Image.new("L", (cote, cote), 255)
    carre.paste(img.convert("L"), ((cote - img.width) // 2, (cote - img.height) // 2))
    return list(carre.resize((24, 24), Image.BILINEAR).getdata())


def _empreinte_couleur(img: Image.Image):
    """Empreinte en couleur (12×12, rouge, vert, bleu) : distingue deux produits de même forme mais de teinte
    différente (même flacon, autre gamme), que l'empreinte en niveaux de gris peut confondre."""
    cote = max(img.size)
    carre = Image.new("RGB", (cote, cote), (255, 255, 255))
    carre.paste(img.convert("RGB"), ((cote - img.width) // 2, (cote - img.height) // 2))
    return [v for px in carre.resize((12, 12), Image.BILINEAR).getdata() for v in px]


def _meme_image(a, b, seuil: float = 14.0) -> bool:
    """Deux empreintes proches (écart moyen sur 255 niveaux) : même photo."""
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a) <= seuil


def _evaluer_image(url, page, rang=0):
    """Télécharge une image de page produit. Retourne un dict de candidat, ou None si elle ne convient pas.
    rang : place de l'image dans la page (0 = photo principale du produit).
    Les dimensions retenues sont celles du produit lui-même, marges blanches retirées (comme à l'impression)."""
    try:
        octets = telecharger_octets(url, referer=page["url"], delai=(4, 12))
    except Exception:
        return None
    with ANALYSES_SIMULTANEES:
        try:
            rgb, echelle = _pour_analyse(octets)
        except Exception:
            return None
        if max(rgb.size) > 3 * min(rgb.size):
            return None  # bandeau
        produit = rogner_marges_blanches(rgb)  # un petit flacon au milieu d'un grand fond blanc reste petit
        if min(produit.size) * echelle < 40:
            return None  # image vide ou presque
        return _candidat(url, octets, rgb, produit, page, rang, echelle)


def _pour_analyse(octets: bytes):
    """(image RVB réduite à COTE_ANALYSE au plus, facteur pour revenir aux dimensions réelles) : on juge une photo sur
    une version réduite, bien plus légère en mémoire ; ses dimensions et sa netteté sont ramenées à l'échelle réelle."""
    img = Image.open(io.BytesIO(octets))
    reelle = max(img.size)
    if reelle > COTE_ANALYSE:
        try:
            img.draft("RGB", (COTE_ANALYSE * 3 // 4, COTE_ANALYSE * 3 // 4))  # JPEG : décodé directement en réduit
        except Exception:
            pass
    img.load()
    if max(img.size) > COTE_ANALYSE:
        img.thumbnail((COTE_ANALYSE, COTE_ANALYSE), Image.BILINEAR)
    rgb = vers_rgb_blanc(img)
    del img
    return rgb, reelle / max(rgb.size)


def _candidat(url, octets, rgb, produit, page, rang=0, echelle=1.0):
    """echelle : rapport entre l'image réelle et la version réduite analysée (dimensions et netteté réelles)."""
    a = analyser_image(rgb)
    q = produit_seul(rgb)
    mini = rgb.copy()
    mini.thumbnail((320, 320))
    return {"miniature": mini, "image": url, "octets": octets if len(octets) <= 2_500_000 else None,
            "titre": page.get("nom", ""), "site": page["site"], "page": page["url"],
            "largeur": round(produit.width * echelle), "hauteur": round(produit.height * echelle),
            "nette": round(resolution_effective(produit) * echelle),
            "blanc": a["blanc"], "studio": a["studio"], "seul": q["seul"], "objets": q["objets"],
            "pastilles": q["pastilles"],
            "verifie": page["niveau"] in NIVEAUX_VERIFIES, "niveau": page["niveau"], "sites": {page["site"]},
            "principale": rang == 0, "_h": _empreinte(produit), "_c": _empreinte_couleur(produit),
            "_sources": [(url, page)]}


_CHAMPS_PHOTO = ("miniature", "image", "octets", "page", "largeur", "hauteur", "nette", "blanc", "studio", "seul",
                 "objets", "pastilles")


def candidat_base(img: Image.Image, source: str = "", url: str = ""):
    """Photo des bases Open Facts (déjà téléchargée) mise en concurrence avec celles du web : même évaluation
    (netteté, fond blanc, produit seul). Son identité est sûre (elle est rangée sous le code du produit)."""
    if img is None:
        return None
    rgb = vers_rgb_blanc(img)
    tampon = io.BytesIO()
    rgb.save(tampon, "JPEG", quality=95)
    page = {"url": url, "site": source or "Base produits", "niveau": "base", "nom": ""}
    c = _candidat(url or f"base:{source}", tampon.getvalue(), rgb, rogner_marges_blanches(rgb), page)
    if not url:
        c["_sources"] = []  # pas d'adresse : pas de recherche de version en grand
    return c


def _evaluer_image_web(r, niveau):
    """Image d'un moteur de recherche d'images (page d'origine non vérifiée) : téléchargée en entier, pour être
    jugée comme les autres. Si elle se révèle être la même photo qu'une photo confirmée par le code, elle s'y
    rattache (et sa version la plus nette est gardée) : voir _classer."""
    url = r.get("image")
    page = {"url": r.get("url") or "", "site": _site(r.get("url") or url), "niveau": niveau,
            "nom": r.get("title") or ""}
    try:
        octets = telecharger_octets(url, referer=page["url"], delai=(4, 10))
    except Exception:
        return None
    with ANALYSES_SIMULTANEES:
        try:
            rgb, echelle = _pour_analyse(octets)
        except Exception:
            return None
        if max(rgb.size) > 3 * min(rgb.size):
            return None
        produit = rogner_marges_blanches(rgb)
        if min(produit.size) * echelle < 40:
            return None
        return _candidat(url, octets, rgb, produit, page, 0, echelle)


def _candidats_web(bruts, code, nom="", deja=(), maxi=16):
    """Images trouvées par les moteurs de recherche d'images, en rapport avec le produit (titre ou adresse citant
    le code, ou titre reprenant le nom), téléchargées et évaluées en parallèle. deja : adresses déjà évaluées."""
    motif = _motif_code(code)
    mots = sorted(set(_mots_utiles(nom)))
    vus, retenus = set(deja), []
    for r in bruts:
        url = r.get("image")
        if not url or url in vus or not _url_publique(url) or IMAGE_A_IGNORER.search(url):
            continue
        vus.add(url)
        texte = _texte_resultat(r)
        cite_code = bool(motif.search(texte))
        accord = 0.0
        if len(mots) >= 2:
            presents = set(_mots_utiles(texte))
            accord = sum(1 for m in mots if m in presents) / len(mots)
        if not cite_code and accord < ACCORD_TITRE_MIN:
            continue  # sans rapport avec le produit
        try:
            w, h = int(r.get("width") or 0), int(r.get("height") or 0)
        except (TypeError, ValueError):
            w = h = 0
        if w and h and max(w, h) < MIN_COTE_VERIFIE:
            continue
        retenus.append((0 if cite_code else 1, -accord, -(w * h), len(retenus), r, "indice" if cite_code else "titre"))
    retenus.sort(key=lambda x: x[:4])
    retenus = retenus[:maxi]
    if not retenus:
        return []
    ex = ThreadPoolExecutor(max_workers=8)
    futures = [ex.submit(_evaluer_image_web, x[4], x[5]) for x in retenus]
    faits, _ = wait(futures, timeout=DELAI_ETAPE)
    ex.shutdown(wait=False, cancel_futures=True)
    sortie = []
    for f in futures:
        if f in faits:
            try:
                c = f.result()
            except Exception:
                c = None
            if c:
                sortie.append(c)
    return sortie


def _agrandir_candidat(c):
    """Plus grande version, réellement plus nette, de la photo d'un candidat, cherchée à partir de chacun des sites
    où elle a été trouvée. Retourne les nouvelles valeurs (dict) ou None ; ne modifie pas le candidat (calcul fait
    en parallèle, appliqué seulement s'il finit à temps)."""
    nette, nouveau = c["nette"], None
    for url, page in list(c["_sources"])[:3]:
        try:
            if c.get("octets") and url == c["image"]:
                octets_ = c["octets"]
            else:
                octets_ = telecharger_octets(url, referer=page["url"])
            with ANALYSES_SIMULTANEES:
                img = vers_rgb_blanc(_ouvrir(octets_))  # petite image (moins de 1 500 px) : c'est elle qu'on agrandit
            mieux = version_grande(url, img, referer=page["url"])
            del img
        except Exception:
            continue
        if mieux and mieux["eff"] > nette * GAIN_MINI:
            mieux.pop("img", None)
            with ANALYSES_SIMULTANEES:
                rgb, echelle = _pour_analyse(mieux["octets"])
                cand = _candidat(mieux["url"], mieux["octets"], rgb, rogner_marges_blanches(rgb), page, 0, echelle)
            nouveau = {k: cand[k] for k in _CHAMPS_PHOTO}
            nouveau["agrandie"] = True
            nette = cand["nette"]
            if nette >= 1500:
                break
    return nouveau


def _candidats_de_pages(pages, maxi=30):
    """Images des pages examinées, téléchargées (non dédoublonnées : voir _classer)."""
    demandes, vus = [], set()
    for p in sorted(pages, key=lambda p: -RANG_NIVEAU[p["niveau"]]):
        for rang, u in enumerate(p["images"][:4]):
            if (u, p["url"]) not in vus:
                vus.add((u, p["url"]))
                demandes.append((u, p, rang))
    demandes = demandes[:maxi]
    if not demandes:
        return []
    ex = ThreadPoolExecutor(max_workers=8)
    futures = [ex.submit(_evaluer_image, u, p, rang) for u, p, rang in demandes]
    faits, _ = wait(futures, timeout=DELAI_ETAPE)
    ex.shutdown(wait=False, cancel_futures=True)
    candidats = []
    for f in futures:
        if f in faits:
            try:
                c = f.result()
            except Exception:
                c = None
            if c:
                candidats.append(c)
    return candidats


# Note d'une photo. « Beauté » (0 à 100) : fond blanc uni (40), netteté réelle (35, pleine note à 1 200 px de
# détails réels), produit seul sans pastille ni autre objet (25). Le classement y ajoute la confiance dans l'identité
# du produit (code confirmé, nombre de sites), si bien qu'une belle photo dont le code n'est pas vérifié ne passe
# devant une photo confirmée que si celle-ci est nettement moins belle.
CONFIANCE = {"base": 30, "fort": 30, "moyen": 22, "indice": 10, "nom": 2, "titre": 0}
BEAUTE_MINI = 35  # en dessous (photo floue, sans fond blanc, encombrée), une photo n'est montrée qu'à défaut


def beaute(c) -> int:
    return round(40 * c["blanc"] + 35 * min(1.0, c["nette"] / 1200) + 25 * c.get("seul", 1.0))


def _noter(c):
    c["beaute"] = beaute(c)
    c["score"] = (c["beaute"] + CONFIANCE.get(c["niveau"], 0) + 12 * min(1.0, (len(c["sites"]) - 1) / 2)
                  + (6 if c["principale"] else 0))  # photo principale d'une page, plutôt qu'une photo de galerie


def _meme_photo(a, b) -> bool:
    return _meme_image(a["_h"], b["_h"]) and _meme_image(a["_c"], b["_c"], 12.0)


def _classer(candidats):
    """Réunit les photos de toutes les sources (bases, pages vérifiées, moteurs d'images), retire les doublons
    (même photo sur plusieurs sites : on garde la version la plus nette ; elle prend la confiance la plus forte
    des sites où elle figure), cherche la version en grand des meilleures, puis classe."""
    for c in candidats:
        _noter(c)
    candidats.sort(key=lambda c: (-c["nette"] - 400 * c["studio"]))
    uniques = []
    for c in candidats:
        for u in uniques:
            if _meme_photo(u, c):
                u["sites"] |= c["sites"]
                u["_sources"] += c["_sources"]
                u["principale"] = u["principale"] or c["principale"]
                if RANG_NIVEAU[c["niveau"]] > RANG_NIVEAU[u["niveau"]]:
                    u["niveau"] = c["niveau"]
                break
        else:
            uniques.append(c)
    for c in uniques:
        _noter(c)
    uniques.sort(key=lambda c: -c["score"])
    # les meilleures photos encore modestes (moins de 1 500 px réels) : on cherche leur version d'origine, en grand
    a_agrandir = [c for c in uniques[:8] if c["nette"] < 1500 and c["_sources"]]
    if a_agrandir:
        ex = ThreadPoolExecutor(max_workers=8)
        futures = {ex.submit(_agrandir_candidat, c): c for c in a_agrandir}
        faits, _ = wait(list(futures), timeout=DELAI_AGRANDIR)
        ex.shutdown(wait=False, cancel_futures=True)
        for f in faits:
            try:
                nouveau = f.result()
            except Exception:
                nouveau = None
            if nouveau:
                futures[f].update(nouveau)
                _noter(futures[f])
    uniques = [c for c in uniques if max(c["largeur"], c["hauteur"]) >= MIN_COTE_VERIFIE or c["niveau"] == "base"]
    for c in uniques:
        c["verifie"] = c["niveau"] in NIVEAUX_VERIFIES
        c["nb_sites"] = len(c["sites"])
        c["sites"] = sorted(c["sites"])
        c.pop("_h", None)
        c.pop("_c", None)
        c.pop("_sources", None)
    # belles photos d'abord ; les photos trop médiocres (floues, sans fond blanc, encombrées) ne viennent qu'après
    uniques.sort(key=lambda c: (c["beaute"] < BEAUTE_MINI, -c["score"]))
    for c in uniques[PHOTOS_GARDEES:]:
        c["octets"] = None  # retéléchargée si elle est choisie (voir obtenir_image)
    return uniques


def _marque_devinee(nom: str) -> str:
    """Marque en tête d'un nom de la forme « Marque - produit - détail » (1 à 3 mots, sans chiffre)."""
    m = re.match(r"^\s*([^-–—|:]{2,30}?)\s+[-–—|:]\s+\S", nom or "")
    if m and 1 <= len(m.group(1).split()) <= 3 and not re.search(r"\d", m.group(1)):
        return m.group(1).strip()
    return ""


def _nom_consensus(pages):
    """Nom et marque du produit les plus cohérents entre les pages (le nom le plus proche des autres)."""
    noms = [p["nom"] for p in pages if p.get("nom") and p["niveau"] != "nom"]
    if not noms:
        return "", ""
    ensembles = [set(_mots_utiles(n)) for n in noms]

    def proximite(i):
        return sum(len(ensembles[i] & ensembles[k]) / max(1, len(ensembles[i] | ensembles[k]))
                   for k in range(len(noms)) if k != i)

    meilleur = noms[max(range(len(noms)), key=lambda i: (proximite(i), -len(noms[i])))]
    marques = Counter(p["marque"] for p in pages if p.get("marque") and p["niveau"] != "nom")
    marque = marques.most_common(1)[0][0] if marques else _marque_devinee(meilleur)
    return meilleur, marque


MOTS_VIDES = {"de", "du", "des", "en", "et", "la", "le", "les", "au", "aux", "pour", "avec", "unite", "unité",
              "unités", "unites", "boite", "boîte", "x1"}


def _nom_pour_requete(nom: str, marque: str = "") -> str:
    """Nom raccourci pour une recherche : 6 mots significatifs, sans quantités ni séparateurs."""
    texte = re.sub(r"\b\d+(?:[.,]\d+)?\s?(?:ml|cl|l|mg|g|gr|kg|x)\b", " ", nom or "", flags=re.I)  # quantités
    mots = [m.strip(",;:()") for m in re.split(r"\s+[-–—|/]\s+|\s+", texte)]
    mots = [m for i, m in enumerate(mots)
            if m and not re.fullmatch(r"[\d.,]+", m) and (i == 0 or m.lower() not in MOTS_VIDES)]
    texte = " ".join(mots[:6])
    if marque and marque.lower() not in texte.lower():
        texte = f"{marque} {texte}"
    return texte


def rechercher_visuels(code: str, nom: str = "", requetes_extra=(), nombre: int = 12, progression=None,
                       image_base=None):
    """Recherche unique du visuel, sur tous les canaux à la fois (voir _rechercher_visuels). Retourne un dict :
      photos   : les photos retenues, la plus belle d'abord (les NOMBRE_PROPOSEES premières sont montrées d'office) ;
      verifies / autres : les mêmes, selon que le code du produit est confirmé ou non ;
      nom, marque : relevés sur les sites (produit inconnu du catalogue) ; journal : lignes lisibles.
    image_base : photo des bases Open Facts (voir candidat_base), mise en concurrence avec celles du web.
    En cas d'incident imprévu, une recherche d'images plus simple (filtrée : titre citant le code ou le nom) prend
    le relais : l'écran n'est jamais bloqué."""
    try:
        return _rechercher_visuels(code, nom, requetes_extra, nombre, progression, image_base)
    except Exception as e:
        code = nettoyer_code(code)
        try:
            autres, msg = propositions_web([code] + ([f"{nom} {code}"] if nom else []), nom=nom, nombre=nombre,
                                           code=code)
        except Exception:
            autres, msg = [], ""
        base = []
        if image_base:
            base = [{k: v for k, v in image_base.items() if not k.startswith("_")}]
            base[0].update({"verifie": True, "nb_sites": 1, "sites": sorted(image_base["sites"]),
                            "beaute": beaute(image_base), "score": 0})
        return {"photos": base + autres, "verifies": base, "autres": autres, "nom": "", "marque": "",
                "journal": [f"Recherche interrompue ({_detail_erreur(e)}) : images web filtrées seulement."]
                + ([msg] if msg else [])}


BUDGET_RECHERCHE = 45  # secondes : passé ce délai, la recherche élargie par le nom n'est pas lancée


def _incidents(erreurs) -> str:
    """Incidents des moteurs de recherche pour le journal : causes distinctes, avec leur nombre."""
    if not erreurs:
        return ""
    groupes = Counter(e.partition(" — ")[2] or e for e in erreurs)
    return " · incidents : " + " | ".join(f"{n} × {c}" if n > 1 else c for c, n in groupes.most_common(3))


def _rechercher_visuels(code, nom="", requetes_extra=(), nombre=12, progression=None, image_base=None):
    """Cascade :
      1. moteurs de recherche (pages et images) interrogés avec le code, sous plusieurs formulations ;
         chaque page trouvée (y compris la page d'origine de chaque image) est ouverte et ne compte que si
         le code y figure ;
      2. si moins de 4 pages confirmées : recherche élargie par le nom (connu, saisi, ou relevé sur une page
         confirmée ou dans les titres des résultats), les pages trouvées étant toujours vérifiées par le code ;
      3. toutes les photos trouvées sont réunies : celles des pages examinées, celles des moteurs d'images (DuckDuckGo
         et Bing Images) dont le titre ou l'adresse cite le code ou reprend le nom, et celle des bases Open Facts.
         Chacune est téléchargée et jugée (fond blanc, netteté réelle, produit seul) ; une même photo trouvée sur
         plusieurs sites n'est gardée qu'une fois, dans sa version la plus nette ; les images sans rapport avec le
         produit sont écartées. Classement : beauté de la photo, puis confiance dans l'identité du produit."""
    debut = time.time()
    code = nettoyer_code(code)
    sortie = {"photos": [], "verifies": [], "autres": [], "nom": "", "marque": "", "journal": [],
              "moteurs_muets": False}
    j = sortie["journal"]
    bilan_moteurs = {}

    def etape(texte):
        if progression:
            try:
                progression(texte)
            except Exception:
                pass

    if len(code) not in (8, 12, 13):
        j.append(f"Code invalide ({len(code)} chiffres) : recherche web impossible.")
        return sortie
    extras = [x.strip() for x in requetes_extra if x and x.strip()]
    nom = (nom or "").strip()
    nom_ref = nom or (extras[0] if extras else "")
    deja, pages, tous_bruts, titres_code = set(), [], [], []
    compte = {"pages": 0}

    def resume(pages_, bilan_, titre):
        avec_code_ = [p for p in pages_ if p["niveau"] != "nom"]
        par_nom_ = [p for p in pages_ if p["niveau"] == "nom"]
        if avec_code_:
            sites = ", ".join(sorted({p["site"] for p in avec_code_}))
            j.append(f"{titre} : {len(avec_code_)} pages contiennent le code ({sites}).")
        else:
            j.append(f"{titre} : aucune page ne contient le code.")
        if par_nom_:
            j.append(f"{titre} : {len(par_nom_)} pages sans le code mais au nom correspondant (à vérifier).")
        if bilan_["refus"]:
            j.append("Pages inaccessibles : " + ", ".join(bilan_["refus"][:6])
                     + (" …" if len(bilan_["refus"]) > 6 else "") + ".")
        if bilan_.get("navigateur"):
            j.append(f"{bilan_['navigateur']} pages n'ont répondu qu'au 2e essai « en navigateur ».")
        if bilan_["sans_code"] or bilan_["lentes"]:
            j.append(f"Pages écartées : {bilan_['sans_code']} sans le code, {bilan_['lentes']} trop lentes.")

    def chercher(req_texte, req_images, titre):
        etape(f"{titre} : interrogation des moteurs de recherche…")
        with ThreadPoolExecutor(max_workers=2) as ex:
            f_texte = ex.submit(_urls_de_recherche, req_texte, code, bilan_moteurs)
            f_images = ex.submit(images_web, req_images, bilan_moteurs)
            avec, sans, err_t, titres = f_texte.result()
            bruts, err_i = f_images.result()
        tous_bruts.extend(bruts)
        titres_code.extend(titres)
        nb_img_code = sum(1 for r in bruts if _motif_code(code).search(_texte_resultat(r)))
        j.append(f"{titre} : {len(set(req_texte)) + len(set(req_images))} recherches · {len(avec)} pages citant le "
                 f"code, {len(sans)} autres pages, {len(bruts)} images dont {nb_img_code} citant le code"
                 + _incidents(err_t + err_i) + ".")
        return avec, sans, bruts

    def examiner(urls, titre, nom_verif):
        nouvelles = []
        for u in urls:
            if _cle_url(u) not in deja and len(nouvelles) < MAX_PAGES:
                deja.add(_cle_url(u))
                nouvelles.append(u)
        if not nouvelles:
            j.append(f"{titre} : aucune nouvelle page à examiner.")
            return []
        etape(f"{titre} : vérification de {len(nouvelles)} pages…")
        trouvees, bilan = _verifier_pages(nouvelles, code, nom_verif)
        compte["pages"] += len(nouvelles)
        resume(trouvees, bilan, titre)
        return trouvees

    # --- 0. Google Images d'abord (si configuré) : ses images et les pages qui les montrent sont vérifiées ; si une
    # photo belle et d'identité sûre en sort, la recherche s'arrête là (rapide). Sinon, recherche complète ci-dessous
    # (les résultats Google, gardés en cache, y sont réutilisés sans nouvelle recherche).
    if google_active() and not extras:  # « Affiner la recherche » (mots ajoutés) : recherche complète directement
        etape("Google Images : recherche du code…")
        try:
            bruts_g = _images_google(code)
            j.append(f"Étape 0 (Google Images) : {len(bruts_g)} images.")
        except Exception as e:
            bruts_g = []
            j.append(f"Étape 0 (Google Images) indisponible ({_detail_erreur(e)}) : recherche complète.")
        if bruts_g:
            pages_g = examiner([r["url"] for r in bruts_g if r.get("url")][:10], "Étape 0 (Google Images)", nom_ref)
            urls_g = {u for p in pages_g for u in p["images"][:4]}
            etape("Google Images : comparaison des photos…")
            with ThreadPoolExecutor(max_workers=2) as ex:
                f_pages = ex.submit(_candidats_de_pages, pages_g)
                f_web = ex.submit(_candidats_web, bruts_g, code, nom_ref, urls_g)
                de_pages_g, du_web_g = f_pages.result(), f_web.result()
            photos_g = _classer(de_pages_g + du_web_g + ([image_base] if image_base else []))
            sure = next((c for c in photos_g if c.get("niveau") in ("base", "fort", "moyen", "indice")), None)
            if sure is not None and sure.get("beaute", 0) >= BEAUTE_GOOGLE:
                sortie["photos"] = photos_g[:nombre]
                sortie["verifies"] = [c for c in sortie["photos"] if c["verifie"]]
                sortie["autres"] = [c for c in sortie["photos"] if not c["verifie"]]
                sortie["nom"], sortie["marque"] = _nom_consensus(pages_g)
                j.append(f"Étape 0 (Google Images) : {len(photos_g)} photos évaluées ; meilleure : {sure['site']} · "
                         f"note {sure['beaute']}/100 · confiance « {sure['niveau']} ». Recherche arrêtée ici "
                         "(« Affiner la recherche » lance la recherche complète).")
                j.append(f"Durée : {time.time() - debut:.0f} s, {compte['pages']} pages examinées.")
                del de_pages_g, du_web_g
                rendre_memoire()
                return sortie
            j.append("Étape 0 (Google Images) : pas de photo à la fois belle et sûre ; recherche complète.")
            pages += pages_g
            del de_pages_g, du_web_g, photos_g

    # --- 1. le code
    req_texte = [code, f'"{code}"', f"code EAN {code}"]
    req_images = [code, f'"{code}"', f"{code} pharmacie"]
    if nom:
        req_texte.append(f"{_nom_pour_requete(nom)} {code}")
        req_images.append(f"{_nom_pour_requete(nom)} {code}")
    for x in extras:
        req_texte.append(f"{x} {code}")
        req_images += [f"{x} {code}", x]
    avec, sans, bruts = chercher(req_texte, req_images, "Étape 1 (code)")
    pages += examiner(avec + _pages_des_images(bruts, code, _mots_utiles(nom_ref)) + sans[:6],
                      "Étape 1 (code)", nom_ref)

    # --- 2. recherche élargie par le nom, pages toujours vérifiées par le code
    nom_trouve, marque_trouvee = _nom_consensus(pages)
    if not nom_trouve and titres_code:  # aucune page ouverte, mais les résultats de recherche donnent le nom
        nom_trouve, marque_trouvee = _nom_des_titres(titres_code, code)
        if nom_trouve:
            j.append(f"Nom lu dans les titres des résultats de recherche : « {nom_trouve[:70]} » (à vérifier).")
    nom_rebond = nom_ref or nom_trouve
    if (nom_ref and nom_trouve and len(nom_trouve) > len(nom_ref)
            and set(_mots_utiles(nom_ref)) <= set(_mots_utiles(nom_trouve))):
        nom_rebond = nom_trouve  # le nom relevé complète celui qu'on avait (« Avene Gel nettoyant » → « … Cleanance … »)
    if len([p for p in pages if p["niveau"] != "nom"]) < 4 and len(_mots_utiles(nom_rebond)) >= 2:
        if time.time() - debut > BUDGET_RECHERCHE:
            j.append("Étape 2 non lancée (recherche déjà longue) : « Affiner la recherche » permet de la relancer.")
        else:
            court = _nom_pour_requete(nom_rebond, marque_trouvee)
            avec2, sans2, bruts2 = chercher([court, f"{court} pharmacie"], [court, f"{court} parapharmacie"],
                                            f"Étape 2 (nom « {court[:45]} »)")
            pages += examiner(avec2 + _pages_des_images(bruts2, code, _mots_utiles(court)) + sans2,
                              "Étape 2 (nom)", nom_rebond)
            nom_trouve2, marque2 = _nom_consensus(pages)
            if nom_trouve2:
                nom_trouve, marque_trouvee = nom_trouve2, marque2

    j.append("Moteurs de recherche : " + (resume_moteurs(bilan_moteurs) or "aucun interrogé") + ".")
    sortie["moteurs_muets"] = moteurs_muets(bilan_moteurs)
    if sortie["moteurs_muets"]:
        j.append("Aucun moteur de recherche n'a répondu : la recherche n'a pas pu se faire (accès refusé au serveur "
                 "de l'application ou trop de recherches en peu de temps). Ce n'est pas que le produit est introuvable.")

    # --- 3. photos de toutes les sources réunies (pages examinées, moteurs d'images, bases), jugées et classées
    etape("Téléchargement et comparaison des photos…")
    urls_pages = {u for p in pages for u in p["images"][:4]}
    with ThreadPoolExecutor(max_workers=2) as ex:
        f_pages = ex.submit(_candidats_de_pages, pages)
        f_web = ex.submit(_candidats_web, tous_bruts, code, nom_rebond, urls_pages)
        de_pages, du_web = f_pages.result(), f_web.result()
    tous = de_pages + du_web + ([image_base] if image_base else [])
    photos = _classer(tous)
    sortie["photos"] = photos[:nombre]
    sortie["verifies"] = [c for c in sortie["photos"] if c["verifie"]]
    sortie["autres"] = [c for c in sortie["photos"] if not c["verifie"]]
    sortie["nom"], sortie["marque"] = _nom_consensus(pages)
    if not sortie["nom"]:
        sortie["nom"], sortie["marque"] = nom_trouve, marque_trouvee
    n_conf = sum(1 for c in photos if c["verifie"])
    n_belles = sum(1 for c in photos if c["beaute"] >= BEAUTE_MINI)
    j.append(f"Photos évaluées : {len(de_pages)} des pages, {len(du_web)} des moteurs d'images"
             + (", 1 des bases produits" if image_base else "") + f" ; {len(photos)} photos différentes après "
             f"retrait des doublons, dont {n_conf} confirmées par le code et {n_belles} jugées belles "
             "(fond blanc, nette, produit seul).")
    if photos:
        m = photos[0]
        j.append(f"Meilleure photo : {m['site']} · note {m['beaute']}/100 (fond blanc {m['blanc']:.0%}, détails "
                 f"≈ {m['nette']} px, {m['objets']} objet(s)" + (f", {m['pastilles']} pastille(s)" if m.get("pastilles")
                                                                  else "") + f") · confiance « {m['niveau']} ».")
    else:
        j.append("Aucune photo utilisable n'a été trouvée.")
    j.append(f"Durée : {time.time() - debut:.0f} s, {compte['pages']} pages examinées.")
    del tous, de_pages, du_web
    rendre_memoire()  # rend tout de suite la mémoire des images examinées (l'hébergement en ligne en accorde peu)
    return sortie
