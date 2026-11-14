import io
import ipaddress
import re
import logging
import asyncio
import urllib.parse
import zipfile
from typing import List, Dict, Any, Optional, Tuple
import httpx
from telegram import Bot
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.models.book import Book
from app.models.telegram_link import TelegramLink
from app.models.topic import Topic
from app.services.topic_resolver import (
    resolve_or_create_topic,
    normalize_genre_slug,
    delete_topic_by_thread_id,
)
from app.services.ai_classifier import classify_book_with_gemini, get_genre_emoji
from app.services.metadata_extractor import extract_internal_book_metadata, is_generic_or_cryptic_filename
from app.services.telegram_service import send_book_document, ThreadNotFoundError
from app.services.series_formatter import format_book_full_description
from app.services.book_identity import book_identity_key

logger = logging.getLogger(__name__)

MAX_DOWNLOAD_SIZE_BYTES = 48 * 1024 * 1024  # 48 MB (Telegram Bot limit is 50MB)
MAX_REDIRECTS = 5
DOWNLOAD_RETRY_ATTEMPTS = 3
HTTP_HEADERS = {
    "User-Agent": "LibroSyncBot/1.0 (+https://github.com/Pdamg10/librosync-bot)",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}
PRIVATE_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "metadata.google.internal",
}

SUPPORTED_BOOK_FORMATS = {"epub", "pdf", "mobi", "azw3", "cbr", "cbz"}
_PLACEHOLDER_METADATA = {
    "", "desconocido", "desconocida", "unknown", "sin titulo", "sin título",
    "none", "null", "n/a", "no disponible",
}


def _normalized_extension(filename: str) -> str:
    """Devuelve la extensión real de un nombre de archivo, sin parámetros de URL."""
    clean = urllib.parse.unquote((filename or "").split("?", 1)[0]).strip()
    clean = clean.replace("\\", "/").rsplit("/", 1)[-1]
    if "." not in clean:
        return ""
    return clean.rsplit(".", 1)[-1].lower()


def detect_book_format(
    content_bytes: bytes,
    filename: str = "",
    expected_format: Optional[str] = None
) -> str:
    """
    Detecta el formato real del archivo por su firma binaria en lugar de confiar
    ciegamente en la URL. Algunos repositorios entregan nombres como
    '2000.epub3.images' aunque el contenido sea un EPUB válido.
    """
    head = (content_bytes or b"")[:1024].lstrip()

    if head.startswith(b"%PDF"):
        return "pdf"

    if head.startswith(b"PK\x03\x04"):
        # Un ZIP puede ser EPUB o CBZ. Comprobamos el mimetype/estructura EPUB
        # y, si no es concluyente, usamos el nombre o el formato esperado.
        try:
            with zipfile.ZipFile(io.BytesIO(content_bytes)) as zf:
                names = set(zf.namelist())
                if "mimetype" in names:
                    mime = zf.read("mimetype")[:80].lower()
                    if b"epub" in mime:
                        return "epub"
                if "META-INF/container.xml" in names:
                    return "epub"
        except Exception:
            pass

        for value in (filename, expected_format or ""):
            ext = _normalized_extension(value) if "." in (value or "") else (value or "").lower()
            if ext in {"cbz", "cbr"}:
                return ext
        # La mayoría de los ZIP descargados de repositorios de libros son EPUB,
        # incluso cuando la URL los etiqueta erróneamente como PDF.
        return "epub"

    ext = _normalized_extension(filename)
    if ext in SUPPORTED_BOOK_FORMATS:
        return ext

    expected = (expected_format or "").lower().lstrip(".")
    if expected in SUPPORTED_BOOK_FORMATS:
        return expected

    return ""


def _safe_export_stem(title: str, max_len: int = 40) -> str:
    """Genera un nombre de archivo seguro sin backslashes en f-strings (Python 3.11)."""
    return (
        re.sub(r"[^a-zA-Z0-9_\- ]", "", title or "")[:max_len]
        .strip()
        .replace(" ", "_")
        or "libro"
    )


def normalize_download_filename(filename: str, detected_format: str = "epub") -> str:
    """Limpia nombres de descarga como '2000.epub3.images' -> '2000.epub'."""
    clean = urllib.parse.unquote((filename or "").split("?", 1)[0]).strip()
    clean = clean.replace("\\", "/").rsplit("/", 1)[-1]

    if not clean:
        return f"libro_descargado.{detected_format or 'epub'}"

    detected = (detected_format or "").lower().lstrip(".")
    lower = clean.lower()
    for suffix in (".epub3.images", ".epub.images", ".epub.noimages", ".epub3"):
        if lower.endswith(suffix):
            clean = clean[: -len(suffix)].rstrip(" ._-") or "libro_descargado"
            return f"{clean}.{detected or 'epub'}"

    ext = _normalized_extension(clean)
    if ext in SUPPORTED_BOOK_FORMATS:
        if detected and ext != detected:
            return f"{clean[: -(len(ext) + 1)]}.{detected}"
        return clean

    # Quitar sufijos técnicos habituales antes de añadir la extensión correcta.
    clean = re.sub(
        r"(?:\.(?:images|noimages|epub\d*|pdf\d*|bin|dat|tmp|download|html?|php))+$",
        "",
        clean,
        flags=re.IGNORECASE,
    ).rstrip(" ._-")
    if not clean:
        clean = "libro_descargado"
    return f"{clean}.{detected_format or 'epub'}"


def build_book_filename(title: str, author: str, file_format: str) -> str:
    """Construye un nombre seguro y de longitud limitada para enviarlo a Telegram."""
    def _sanitize(value: str, limit: int, fallback: str) -> str:
        clean = re.sub(r"[^a-zA-Z0-9À-ÿ_\-. ]", "", str(value or "")).strip(" ._-")
        clean = re.sub(r"\s+", " ", clean)
        return (clean[:limit].rstrip(" ._-") or fallback)

    safe_title = _sanitize(title, 90, "Libro")
    safe_author = _sanitize(author, 60, "Desconocido")
    return f"{safe_title} - {safe_author}.{file_format or 'epub'}"


def _is_placeholder_metadata(value: Any) -> bool:
    return not isinstance(value, str) or value.strip().lower() in _PLACEHOLDER_METADATA


def _clean_meta_value(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _looks_like_generic_title(title: str, file_format: str = "epub") -> bool:
    """Detecta títulos que en realidad son el nombre críptico del archivo."""
    if _is_placeholder_metadata(title):
        return True
    candidate = title if "." in title else f"{title}.{file_format}"
    return is_generic_or_cryptic_filename(candidate)

LIBGEN_MIRRORS = [
    "https://libgen.is",
    "http://libgen.is",
    "https://libgen.rs",
    "https://libgen.st",
    "https://libgen.li",
    "https://libgen.vg",
]
LIBGEN_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
}

SPANISH_STOP_WORDS = {
    "el", "la", "los", "las", "un", "una", "unos", "unas", "de", "del",
    "a", "al", "en", "y", "e", "o", "u", "por", "para", "con", "sin", "sobre",
    "que", "se", "su", "sus", "te", "me", "mi", "mis", "tu", "tus", "lo", "le", "les",
    "libro", "libros", "saga", "serie", "tomo", "parte", "vol", "volumen",
    "by", "the", "of", "and", "in", "to",
}

_EXCLUDED_ARCHIVE_COLLECTIONS = {
    "printdisabled",
    "inlibrary",
    "usfederalcourts",
    "usgovernmentdocuments",
    "government-documents",
}


def split_title_author_query(query: str) -> Tuple[str, str]:
    """
    Detecta consultas compuestas del tipo 'Título - Autor', 'Título por Autor' o 'Título by Autor'.
    Devuelve (title_part, author_part), o (query, '') si no hay separador explícito.
    """
    clean = re.sub(r"\s+", " ", (query or "")).strip()
    if not clean:
        return "", ""

    for pattern in (
        r"^(.+?)\s+[-–—|]\s+(.+)$",
        r"^(.+?)\s+(?:por|by)\s+(.+)$",
    ):
        match = re.match(pattern, clean, flags=re.IGNORECASE)
        if match:
            left = match.group(1).strip(" -–—|:,")
            right = match.group(2).strip(" -–—|:,")
            if len(left) >= 2 and len(right) >= 2:
                return left, right
    return clean, ""


def build_query_variants(query: str) -> List[str]:
    """
    Construye variantes ordenadas de búsqueda (desde la más específica hasta el título o autor por separado)
    para evitar que motores estrictos devuelvan vacío cuando el usuario escribe 'Título - Autor' o frases largas.
    """
    clean = re.sub(r"\s+", " ", (query or "")).strip()
    if not clean:
        return []

    title_part, author_part = split_title_author_query(clean)
    candidates: List[str] = []

    def _add(val: str) -> None:
        v = re.sub(r"\s+", " ", (val or "")).strip(" -–—|:,")
        if v and all(v.lower() != c.lower() for c in candidates):
            candidates.append(v)

    def _core_two_words(terms_str: str) -> str:
        tokens = [w for w in terms_str.split() if len(w) > 2]
        if len(tokens) < 3:
            return ""
        # Elegir las 2 palabras con mayor carga semántica (mayor longitud) preservando su orden original
        ranked = sorted(enumerate(tokens), key=lambda item: (-len(item[1]), item[0]))[:2]
        ranked.sort(key=lambda item: item[0])
        return " ".join( word for _, word in ranked )

    if title_part and author_part:
        _add(f"{title_part} {author_part}")
        _add(title_part)
        _, stripped_title = build_search_terms(title_part)
        if stripped_title and len(stripped_title.split()) >= 2:
            _add(stripped_title)
            core = _core_two_words(stripped_title)
            if core:
                _add(core)
        _add(author_part)
        author_tokens = [w for w in re.findall(r"\w+", author_part) if len(w) >= 5]
        if len(author_part.split()) >= 2 and author_tokens:
            _add(author_tokens[-1])
    else:
        _add(clean)
        _, stripped = build_search_terms(clean)
        if stripped and len(stripped.split()) >= 2:
            _add(stripped)
            core = _core_two_words(stripped)
            if core:
                _add(core)
        clean_tokens = [w for w in re.findall(r"\w+", clean) if len(w) >= 5]
        if len(clean.split()) == 2 and clean_tokens:
            _add(clean_tokens[-1])

    return candidates


def build_search_terms(query: str) -> Tuple[str, str]:
    """Genera términos de búsqueda limpios sin palabras vacías para motores booleanos."""
    clean_q = re.sub(r"[^\w\s]", " ", query).strip()
    words = clean_q.split()
    filtered = [w for w in words if w.lower() not in SPANISH_STOP_WORDS and len(w) > 1]
    if not filtered:
        filtered = [w for w in words if len(w) > 1] or words
    boolean_terms = " AND ".join(filtered)
    raw_query = " ".join(filtered)
    return boolean_terms, raw_query


def parse_libgen_size(size_str: str) -> int:
    """Convierte cadenas de tamaño como '12 MB', '450 kB', '1.2 GB' a bytes enteros."""
    if not size_str:
        return 0
    size_str = size_str.strip()
    match = re.match(r"^([\d\.]+)\s*([a-zA-Z]+)$", size_str)
    if not match:
        return 0
    try:
        val = float(match.group(1))
        unit = match.group(2).lower()
        if "g" in unit:
            return int(val * 1024 * 1024 * 1024)
        if "m" in unit:
            return int(val * 1024 * 1024)
        if "k" in unit:
            return int(val * 1024)
        return int(val)
    except (ValueError, TypeError):
        return 0


def format_size(size_bytes: int) -> str:
    """Convierte bytes a formato legible (KB o MB)."""
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def clean_author_name(raw_name: Any) -> str:
    """Limpia autores: 'Cervantes Saavedra, Miguel de, 1547-1616' -> 'Miguel de Cervantes Saavedra'."""
    if not raw_name:
        return "Desconocido"
    if isinstance(raw_name, (list, tuple)):
        items = [x for x in raw_name if x]
        if not items:
            return "Desconocido"
        if len(items) == 1:
            raw_name = items[0]
        else:
            cleaned_list: List[str] = []
            for item in items[:3]:
                c = clean_author_name(item)
                if c and c != "Desconocido" and c not in cleaned_list:
                    cleaned_list.append(c)
            return ", ".join(cleaned_list) if cleaned_list else "Desconocido"

    text = re.sub(r"\s+", " ", str(raw_name)).strip()
    # Quitar aclaraciones y fechas de nacimiento/fallecimiento.
    text = re.sub(r"\s*\([^)]*\)", "", text).strip()
    text = re.sub(r"[,\s]*\b\d{3,4}\s*[-–—]\s*\d{0,4}\b\s*$", "", text).strip(" ,;")

    parts = [part.strip() for part in text.split(",") if part.strip()]
    if len(parts) == 2:
        p0_words = parts[0].split()
        p1_words = parts[1].split()
        if len(p0_words) <= 2 and (
            len(p1_words) <= 2
            or parts[1].lower().endswith((" de", " del", " la", " las", " los", " van", " von"))
        ):
            text = f"{parts[1]} {parts[0]}".strip()
        else:
            text = ", ".join(parts)
    elif len(parts) > 2:
        dedup_parts: List[str] = []
        for p in parts:
            if p not in dedup_parts:
                dedup_parts.append(p)
        text = ", ".join(dedup_parts[:3])

    text = re.sub(r"\s*-\s*", "-", text)
    text = re.sub(r"\s+", " ", text).strip(" ,;")
    return text or "Desconocido"


_LANGUAGE_ALIASES: Dict[str, set] = {
    "Español": {"es", "esp", "spa", "spanish", "español", "espanol", "castellano", "castilian"},
    "Inglés": {"en", "eng", "english", "inglés", "ingles"},
    "Francés": {"fr", "fre", "fra", "french", "francés", "frances"},
    "Alemán": {"de", "ger", "deu", "german", "alemán", "aleman"},
    "Italiano": {"it", "ita", "italian", "italiano"},
    "Portugués": {"pt", "por", "portuguese", "portugués", "portugues"},
    "Rumano": {"ro", "ron", "rum", "romanian", "rumano"},
    "Esperanto": {"eo", "epo", "esperanto"},
    "Húngaro": {"hu", "hun", "hungarian", "húngaro", "hungaro"},
    "Ruso": {"ru", "rus", "russian", "ruso"},
    "Japonés": {"ja", "jpn", "japanese", "japonés", "japones"},
    "Chino": {"zh", "zho", "chi", "chinese", "chino"},
    "Árabe": {"ar", "ara", "arabic", "árabe", "arabe"},
    "Latín": {"la", "lat", "latin", "latín"},
    "Neerlandés": {"nl", "nld", "dut", "dutch", "neerlandés", "neerlandes"},
    "Catalán": {"ca", "cat", "catalan", "catalán"},
    "Griego": {"el", "ell", "gre", "greek", "griego"},
    "Polaco": {"pl", "pol", "polish", "polaco"},
    "Sueco": {"sv", "swe", "swedish", "sueco"},
    "Danés": {"da", "dan", "danish", "danés", "danes"},
    "Finés": {"fi", "fin", "finnish", "finés", "fines"},
    "Noruego": {"no", "nor", "norwegian", "noruego"},
    "Checo": {"cs", "ces", "cze", "czech", "checo"},
    "Hebreo": {"he", "heb", "hebrew", "hebreo"},
}


def _known_language_label(raw_value: Any) -> Optional[str]:
    """Devuelve la etiqueta canónica solo si el valor parece un idioma conocido."""
    token = re.split(r"[;,/|()\[\]]", str(raw_value or "").strip().lower())[0].strip()
    if not token:
        return None
    base = token.split("-")[0].strip()
    for label, codes in _LANGUAGE_ALIASES.items():
        if token in codes or base in codes:
            return label
    return None


def normalize_language(raw_language: Any) -> Optional[str]:
    """Normaliza códigos y nombres de idioma de las distintas fuentes."""
    if isinstance(raw_language, (list, tuple)):
        raw_language = raw_language[0] if raw_language else ""
    if isinstance(raw_language, dict):
        raw_language = raw_language.get("key") or raw_language.get("name") or ""
    value = str(raw_language or "").strip()
    if not value:
        return None

    known = _known_language_label(value)
    if known:
        return known
    return value.title()[:40]


def extract_title_language(raw_title: Any) -> Tuple[str, Optional[str]]:
    """
    Separa el idioma cuando el título de la fuente lo incluye entre paréntesis,
    por ejemplo: 'Don Quijote (Spanish)' -> ('Don Quijote', 'Español').

    Solo se elimina el paréntesis si contiene un idioma reconocido; así no se
    mutilan títulos como 'El Quijote (Edición ilustrada)'.
    """
    title = str(raw_title or "").strip()
    match = re.search(r"\s*[\(\[]([^\(\)\[\]]+)[\)\]]\s*$", title)
    if match:
        language = _known_language_label(match.group(1))
        if language:
            cleaned = title[: match.start()].strip(" -–—:,")
            if cleaned:
                return cleaned, language
    return title, None


def clean_book_title_and_author(
    raw_title: Any,
    raw_author: Any = "Desconocido",
    filename: str = "",
) -> Tuple[str, str]:
    """
    Limpia títulos y autores de repositorios externos:
    - Quita prefijos/sufijos spam ('Downloaden ... PDF Gratis', 'eBook ... Free Download').
    - Quita el nombre del autor cuando viene repetido dentro del título.
    - Corrige metadatos invertidos en LibGen ('Apellido, Nombre - Título' con autor='Título').
    - Si el título es idéntico al autor, genérico ('Brandon Sanderson EPUB') o numérico,
      extrae el título real del nombre del archivo ('Brandon Sanderson - [Mistborn 01] - The Final Empire.epub').
    """
    from difflib import SequenceMatcher

    author = clean_author_name(raw_author)
    title = re.sub(r"\s+", " ", str(raw_title or "")).strip()

    def _norm(s: str) -> str:
        clean_s = re.sub(r"[^a-zA-Z0-9]", "", str(s or "")).strip()
        return normalize_genre_slug(s) if clean_s else ""

    # 1. Limpiar envoltorios spam habituales en LibGen/Archive
    title = re.sub(
        r"^(?:downloaden|descargar|download|ebook|free\s+ebook|libro\s+gratis)\s+",
        "",
        title,
        flags=re.IGNORECASE,
    ).strip()
    title = re.sub(
        r"\s+(?:(?:epub|pdf|mobi)\s+)?(?:free\s+download|pdf\s+gratis|epub\s+gratis|descarga\s+gratis|gratis)\b.*$",
        "",
        title,
        flags=re.IGNORECASE,
    ).strip(" -–—|:,")

    # Quitar editorial inicial entre paréntesis p.ej. "(Cambridge Scholars Publishing) Title"
    m_pub = re.match(r"^\([^()]{3,50}\)\s+(.{4,})$", title)
    if m_pub:
        title = m_pub.group(1).strip()

    # Quitar dominios/marcas de agua entre paréntesis al final p.ej. "(1001ebooks.club)"
    title = re.sub(
        r"\s*[\(\[][^()\[\]]*\.(?:club|com|org|net|es|info|me|io|ru)[^()\[\]]*[\)\]]\s*$",
        "",
        title,
        flags=re.IGNORECASE,
    ).strip()

    author_slug = _norm(author) if author and author != "Desconocido" else ""

    # Quitar autor tras barra oblicua p.ej. "The Far Right in Latin America / Cristóbal Rovira Kaltwasser"
    if " / " in title and author_slug:
        slash_parts = [p.strip() for p in title.split(" / ") if p.strip()]
        if len(slash_parts) == 2:
            right_slug = _norm(slash_parts[1])
            author_subslugs = [_norm(a) for a in author.split(",") if _norm(a)]
            if (
                right_slug in author_slug
                or author_slug in right_slug
                or any(s in right_slug or right_slug in s for s in author_subslugs if len(s) >= 5)
            ):
                title = slash_parts[0]

    # 2. Separar si el título viene como "Autor - Título" o "Título - Autor"
    if " - " in title or " – " in title or " — " in title:
        parts = [p.strip() for p in re.split(r"\s+[-–—]\s+", title) if p.strip()]
        if len(parts) >= 2:
            rest_title = " - ".join(parts[1:]).strip()
            rest_slug = _norm(rest_title)
            # Detectar columnas invertidas en LibGen: raw_title="Apellido, Nombre - Título" y raw_author="Título"
            if (
                author_slug
                and rest_slug
                and (
                    rest_slug == author_slug
                    or SequenceMatcher(None, rest_slug, author_slug).ratio() >= 0.78
                )
            ):
                author = clean_author_name(parts[0])
                author_slug = _norm(author)
                title = rest_title
            elif "," in parts[0] and len(parts[0].split()) <= 4 and (
                not author_slug or _norm(parts[0]) == author_slug
            ):
                author = clean_author_name(parts[0])
                author_slug = _norm(author)
                title = rest_title
            elif author_slug:
                non_author = [p for p in parts if _norm(p) != author_slug]
                if non_author:
                    title = " - ".join(non_author).strip()
            elif author == "Desconocido":
                if len(parts[-1].split()) <= 4 and not re.search(r"\d", parts[-1]):
                    author = clean_author_name(parts[-1])
                    author_slug = _norm(author)
                    title = " - ".join(parts[:-1]).strip()

    # 3. Si tenemos filename, extraer metadatos del archivo para completar autor o título genérico
    f_title, f_author = ("", "Desconocido")
    if filename:
        f_title, f_author = parse_archive_filename_metadata(filename, fallback_author=author)
        if (not author or author == "Desconocido") and f_author and f_author != "Desconocido":
            author = f_author
            author_slug = _norm(author)

    # 4. Quitar sufijo "by Autor" / "por Autor" / "(Autor)" o autor pegado al inicio/final del título
    if author_slug:
        m_by = re.search(r"\s+(?:by|por)\s+([^(\[\]]+)$", title, flags=re.IGNORECASE)
        if m_by and _norm(m_by.group(1)) == author_slug:
            title = title[: m_by.start()].strip(" -–—:,")
        m_paren = re.search(r"\s*\(([^()]+)\)\s*$", title)
        if m_paren and (author_slug in _norm(m_paren.group(1)) or _norm(m_paren.group(1)) in author_slug):
            title = title[: m_paren.start()].strip(" -–—:,")

        if "," not in author:
            author_tokens = author.split()
            title_tokens = title.split()
            if len(author_tokens) >= 2 and len(title_tokens) > len(author_tokens):
                head_slug = _norm(" ".join(title_tokens[: len(author_tokens)]))
                tail_slug = _norm(" ".join(title_tokens[-len(author_tokens) :]))
                if head_slug == author_slug:
                    title = " ".join(title_tokens[len(author_tokens) :]).strip(" -–—:,.")
                elif tail_slug == author_slug:
                    title = " ".join(title_tokens[: -len(author_tokens)]).strip(" -–—:,.")

    # 5. Quitar prefijo numérico de ID de Scribd/Calibre (p. ej. "760888864 Antes De Diciembre")
    title = re.sub(r"^\d{6,12}[\s_\-]+", "", title).strip()

    # 6. Detectar si el título resultante es en realidad sólo el nombre del autor o un paquete genérico
    title_without_fmt = re.sub(
        r"\b(?:epub|pdf|mobi|ebook|collection|coleccion|complete\s+works|obras\s+completas|pack|books?|libros?)\b",
        "",
        title,
        flags=re.IGNORECASE,
    ).strip(" -–—_,.;:()[]")
    title_slug = _norm(title_without_fmt)

    is_only_author_or_generic = (
        not title_slug
        or (author_slug and title_slug == author_slug)
        or _looks_like_generic_title(title)
    )

    if is_only_author_or_generic and f_title and f_title != "Sin título":
        if _norm(f_title) != author_slug and not _looks_like_generic_title(f_title):
            title = f_title

    return (title or "Sin título").strip(), (author or "Desconocido").strip()


def _is_valid_book_result(title: str, author: str, query: str = "") -> bool:
    """
    Verifica que un resultado tenga un título de libro real y no sea únicamente
    el nombre del autor, un expediente judicial ('A v. B') o un identificador genérico.
    """
    clean_t = (title or "").strip()
    if not clean_t or clean_t.lower() in {"sin título", "sin titulo", "libro", "desconocido", "unknown"}:
        return False
    if _looks_like_generic_title(clean_t):
        return False

    t_slug = normalize_genre_slug(clean_t)
    if len(t_slug) < 2:
        return False

    # Descartar litigios/expedientes judiciales ("Juan Felipe Melendez v. Eric Arnold")
    if re.search(r"\b(?:v|vs)\.\s+[A-ZÁÉÍÓÚÑ]", clean_t) and (not author or author == "Desconocido"):
        return False

    a_slug = normalize_genre_slug(author) if author and author != "Desconocido" else ""
    if a_slug and t_slug == a_slug:
        return False

    if query and (not author or author == "Desconocido"):
        q_slug = normalize_genre_slug(query)
        # Si el usuario buscó un nombre propio (2-3 palabras) y el resultado no tiene autor
        # y su "título" es exactamente la consulta sin más palabras, suele ser un documento huérfano
        if q_slug and t_slug == q_slug and 2 <= len(query.split()) <= 3:
            _, author_part = split_title_author_query(query)
            if author_part and normalize_genre_slug(author_part) == t_slug:
                return False

    return True


def parse_archive_filename_metadata(
    filename: str,
    fallback_author: str = "Desconocido",
) -> Tuple[str, str]:
    """
    Extrae (título, autor) limpios desde el nombre de un archivo de repositorio
    como 'Brandon Sanderson - [Mistborn 01] - The Final Empire (v5.0).epub' o
    'GabrielGarciaMarquez-CienAnosDeSoledad.EPUB'.
    """
    clean = urllib.parse.unquote(str(filename or "")).split("?", 1)[0]
    clean = clean.replace("\\", "/").rsplit("/", 1)[-1]
    stem = re.sub(r"\.(?:epub3?|pdf|mobi|azw3|cb[rz])(?:\.images|\.noimages)?$", "", clean, flags=re.IGNORECASE)
    stem = re.sub(r"^\d{6,12}[\s_\-]+", "", stem)
    stem = re.sub(r"(?:_compress|_text|_bw|_scan)$", "", stem, flags=re.IGNORECASE)

    # Separar CamelCase pegado tras guion, ej: "GabrielGarciaMarquez-CienAnosDeSoledad"
    def _unstick_camel(text: str) -> str:
        s = re.sub(r"([a-záéíóúñ])([A-ZÁÉÍÓÚÑ])", r"\1 \2", text)
        s = re.sub(r"([A-ZÁÉÍÓÚÑ])([A-ZÁÉÍÓÚÑ][a-záéíóúñ])", r"\1 \2", s)
        return s

    stem = stem.replace("_", " ").strip()
    if "-" in stem and " - " not in stem:
        hy_parts = [p.strip() for p in stem.split("-") if p.strip()]
        if len(hy_parts) == 2 and any(re.search(r"[a-z][A-Z]", p) for p in hy_parts):
            stem = f"{_unstick_camel(hy_parts[0])} - {_unstick_camel(hy_parts[1])}"
        elif len(hy_parts) >= 2:
            stem = " ".join(hy_parts)

    # Quitar etiquetas técnicas o dominios finales entre paréntesis: (epub), (retail), (v5.0), (1001ebooks.club)
    while True:
        new_stem = re.sub(
            r"\s*[\(\[](?:epub|pdf|mobi|azw3|retail|v\d+(?:\.\d+)?|r\d+(?:\.\d+)?|\d{4,6}|[^()\[\]]*\.(?:club|com|org|net|es|info|me|io|ru)[^()\[\]]*)[\)\]]\s*$",
            "",
            stem,
            flags=re.IGNORECASE,
        ).strip()
        if new_stem == stem:
            break
        stem = new_stem

    author = clean_author_name(fallback_author)
    author_slug = normalize_genre_slug(author) if author != "Desconocido" else ""

    parts = [p.strip() for p in re.split(r"\s+[-–—]\s+", stem) if p.strip()]
    if len(parts) >= 2:
        if author_slug:
            remaining = [p for p in parts if normalize_genre_slug(p) != author_slug]
            if remaining:
                cleaned_parts = [re.sub(r"^\[(.*)\]$", r"\1", p).strip() for p in remaining]
                title = " - ".join(cleaned_parts)
                return title, author
        else:
            first_cand = clean_author_name(parts[0])
            last_cand = clean_author_name(parts[-1])
            if not re.search(r"[\d\[\]]", parts[0]) and len(parts[0].split()) <= 4:
                author = first_cand
                cand_slug = normalize_genre_slug(author)
                rem = [p for p in parts[1:] if normalize_genre_slug(p) != cand_slug]
                cleaned_parts = [re.sub(r"^\[(.*)\]$", r"\1", p).strip() for p in (rem or parts[1:])]
                return " - ".join(cleaned_parts), author
            if not re.search(r"[\d\[\]]", parts[-1]) and len(parts[-1].split()) <= 4:
                author = last_cand
                cand_slug = normalize_genre_slug(author)
                rem = [p for p in parts[:-1] if normalize_genre_slug(p) != cand_slug]
                cleaned_parts = [re.sub(r"^\[(.*)\]$", r"\1", p).strip() for p in (rem or parts[:-1])]
                return " - ".join(cleaned_parts), author

    stem_clean = _unstick_camel(stem).strip(" -–—_.")
    if author_slug and normalize_genre_slug(stem_clean) != author_slug and "," not in author:
        author_tokens = author.split()
        stem_tokens = stem_clean.split()
        if normalize_genre_slug(stem_clean).endswith(author_slug) and len(stem_tokens) > len(author_tokens):
            tail_slug = normalize_genre_slug(" ".join(stem_tokens[-len(author_tokens) :]))
            if tail_slug == author_slug:
                stem_clean = " ".join(stem_tokens[: -len(author_tokens)]).strip(" -–—")
                stem_tokens = stem_clean.split()
        if normalize_genre_slug(stem_clean).startswith(author_slug) and len(stem_tokens) > len(author_tokens):
            head_slug = normalize_genre_slug(" ".join(stem_tokens[: len(author_tokens)]))
            if head_slug == author_slug:
                stem_clean = " ".join(stem_tokens[len(author_tokens) :]).strip(" -–—")

    return stem_clean or "Sin título", author


async def _fetch_archive_files(
    client: httpx.AsyncClient,
    identifier: str,
    sem: Optional[asyncio.Semaphore] = None,
    max_books: int = 1,
) -> List[Dict[str, Optional[Dict[str, Any]]]]:
    """
    Obtiene las variantes EPUB/PDF de un item de Internet Archive.

    Si el item es una colección de varios libros de un autor (ej. 'Brandon Sanderson EPUB'),
    agrupa los archivos por obra base (stem) y devuelve hasta `max_books` obras distintas,
    conservando el par EPUB/PDF de cada una.
    """
    by_stem: Dict[str, Dict[str, Optional[Dict[str, Any]]]] = {}

    def _stem_key(clean_name: str) -> str:
        stem = re.sub(
            r"(?:_text|_bw|_scan)?\.(?:epub|pdf)$",
            "",
            clean_name,
            flags=re.IGNORECASE,
        )
        return normalize_genre_slug(stem) or clean_name.lower()

    def _consider(name: str, size: int, expected_format: str = "") -> None:
        clean_name = urllib.parse.unquote(str(name or "")).split("?", 1)[0]
        low = clean_name.lower()
        if not clean_name or low.startswith("_") or "/" in clean_name:
            return
        if low.endswith(("lcp.epub", "_encrypted.epub", "_chocr.html.gz", "_daisy.zip")):
            return
        # Descartar volcados judiciales de PACER (gov.uscourts.*)
        if re.match(r"^gov\.uscourts\.", low):
            return

        fmt = ""
        if low.endswith(".epub") or expected_format.upper() == "EPUB":
            fmt = "epub"
        elif low.endswith(".pdf") or expected_format in ("Text PDF", "Image Container PDF"):
            fmt = "pdf"
        if not fmt:
            return

        if size and (size > MAX_DOWNLOAD_SIZE_BYTES or size < 10000):
            return

        s_key = _stem_key(clean_name)
        bucket = by_stem.setdefault(s_key, {"epub": None, "pdf": None})
        current = bucket.get(fmt)
        if not current or size > int(current.get("size", 0) or 0):
            bucket[fmt] = {"name": clean_name, "size": size, "format": fmt}

    async def _run_queries() -> List[Dict[str, Optional[Dict[str, Any]]]]:
        # 1. Listado HTML del directorio (rápido y con tamaños).
        try:
            from bs4 import BeautifulSoup
            resp = await client.get(f"https://archive.org/download/{identifier}/", timeout=4.5)
            if resp.status_code == 200 and "directory-listing-table" in resp.text:
                soup = BeautifulSoup(resp.text, "html.parser")
                for row in soup.select("table.directory-listing-table tr"):
                    link = row.find("a", href=True)
                    if not link:
                        continue
                    tds = row.find_all("td")
                    size_text = tds[2].get_text(strip=True) if len(tds) >= 3 else ""
                    _consider(link["href"], parse_libgen_size(size_text))
                if by_stem:
                    return list(by_stem.values())[: max(1, max_books)]
        except Exception as e:
            logger.debug(f"Listado de Internet Archive falló para {identifier}: {e}")

        # 2. Respaldo: listado JSON de archivos del item.
        try:
            resp = await client.get(f"https://archive.org/metadata/{identifier}/files", timeout=4.0)
            if resp.status_code == 200:
                for f in resp.json().get("result", []):
                    try:
                        size = int(f.get("size", 0) or 0)
                    except (ValueError, TypeError):
                        size = 0
                    _consider(f.get("name", ""), size, f.get("format", ""))
        except Exception as e:
            logger.debug(f"Metadatos de archivos fallaron para {identifier}: {e}")

        return list(by_stem.values())[: max(1, max_books)]

    if sem is not None:
        async with sem:
            return await _run_queries()
    return await _run_queries()


async def search_internet_archive(query: str, limit: int = 5) -> List[Dict[str, Any]]:
    """Busca libros en Internet Archive con descarga directa en EPUB o PDF en paralelo y de alta velocidad."""
    results: List[Dict[str, Any]] = []
    variants = build_query_variants(query)
    if not variants:
        return results

    ia_search_url = "https://archive.org/advancedsearch.php"
    ia_sem = asyncio.Semaphore(4)

    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True, headers=HTTP_HEADERS) as client:
            async def _inspect_doc(doc: Dict[str, Any]) -> List[Dict[str, Any]]:
                identifier = str(doc.get("identifier") or "").strip()
                if not identifier or identifier.lower().startswith("gov.uscourts."):
                    return []

                raw_title = doc.get("title") or identifier
                if isinstance(raw_title, (list, tuple)):
                    raw_title = raw_title[0] if raw_title else identifier
                title = str(raw_title).strip() or identifier
                title, title_lang = extract_title_language(title)
                creator = clean_author_name(doc.get("creator") or "Desconocido")
                year = str(doc.get("year") or "").strip() or None
                language = normalize_language(doc.get("language")) or title_lang

                # Descartar libros de préstamo cerrado / DRM o volcados judiciales/gubernamentales.
                if str(doc.get("access-restricted-item") or "").lower() in ("true", "1", "yes"):
                    return []
                raw_col = doc.get("collection") or []
                if isinstance(raw_col, str):
                    col_set = {raw_col.lower()}
                elif isinstance(raw_col, (list, tuple)):
                    col_set = {str(c).lower() for c in raw_col if c}
                else:
                    col_set = set()
                if col_set & _EXCLUDED_ARCHIVE_COLLECTIONS or any(
                    ex in " ".join(col_set) for ex in _EXCLUDED_ARCHIVE_COLLECTIONS
                ):
                    return []

                try:
                    file_buckets = await _fetch_archive_files(
                        client,
                        identifier,
                        sem=ia_sem,
                        max_books=max(1, limit),
                    )
                    if not file_buckets:
                        return []

                    is_multi_book_item = len(file_buckets) > 1
                    doc_variants: List[Dict[str, Any]] = []

                    for bucket in file_buckets:
                        primary_obj = bucket.get("epub") or bucket.get("pdf")
                        if not primary_obj:
                            continue
                        primary_fname = str(primary_obj.get("name") or "")

                        if is_multi_book_item:
                            b_title, b_author = clean_book_title_and_author("", creator, primary_fname)
                            if not _is_valid_book_result(b_title, b_author, query):
                                b_title, b_author = clean_book_title_and_author(title, creator, primary_fname)
                        else:
                            b_title, b_author = clean_book_title_and_author(title, creator, primary_fname)

                        if not _is_valid_book_result(b_title, b_author, query):
                            continue

                        for fmt_clean in ("epub", "pdf"):
                            chosen = bucket.get(fmt_clean)
                            if not chosen:
                                continue
                            fname = chosen["name"]
                            size_b = int(chosen.get("size", 0) or 0)
                            dl_url = (
                                f"https://archive.org/download/{identifier}/"
                                f"{urllib.parse.quote(fname, safe='/')}"
                            )
                            doc_variants.append({
                                "source": "Internet Archive",
                                "title": b_title,
                                "author": b_author,
                                "year": year,
                                "language": language,
                                "format": fmt_clean,
                                "filename": fname,
                                "size_bytes": size_b,
                                "size_str": format_size(size_b) if size_b else "Descarga directa",
                                "download_url": dl_url,
                                "identifier": identifier,
                            })
                    return doc_variants
                except Exception as e:
                    logger.debug(
                        f"No se pudo inspeccionar el item de Internet Archive "
                        f"{identifier}: {type(e).__name__}: {e}"
                    )
                    return []

            seen_urls: set = set()
            seen_term_keys: set = set()
            unique_ia_variants: List[Tuple[str, str, str]] = []
            for q_variant in variants:
                boolean_terms, raw_terms = build_search_terms(q_variant)
                if not boolean_terms or not raw_terms:
                    continue
                term_key = raw_terms.lower()
                if term_key in seen_term_keys:
                    continue
                seen_term_keys.add(term_key)
                unique_ia_variants.append((q_variant, boolean_terms, raw_terms))
                if len(unique_ia_variants) >= 3:
                    break

            for q_variant, boolean_terms, raw_terms in unique_ia_variants:
                terms = [w for w in raw_terms.split() if w]
                field_clauses = (
                    " AND ".join(f"(title:({w}) OR creator:({w}))" for w in terms)
                    if terms
                    else boolean_terms
                )
                q_filter = (
                    f"mediatype:(texts) AND ({field_clauses}) "
                    f'AND (format:(EPUB) OR format:("Text PDF") OR format:(PDF)) '
                    f"AND -collection:(printdisabled) AND -collection:(inlibrary) "
                    f"AND -collection:(usfederalcourts) AND -collection:(usgovernmentdocuments) "
                    f"AND -collection:(government-documents)"
                )
                params = {
                    "q": q_filter,
                    "fl[]": [
                        "identifier", "title", "creator", "year", "language",
                        "format", "downloads", "collection", "access-restricted-item",
                    ],
                    "sort[]": "downloads desc",
                    "rows": str(min(limit + 4, 12)),
                    "output": "json",
                }

                resp = None
                for attempt in range(2):
                    try:
                        resp = await client.get(
                            ia_search_url,
                            params=params,
                            timeout=4.5 if attempt == 0 else 6.0,
                        )
                        if resp.status_code == 200:
                            break
                    except httpx.TimeoutException:
                        if attempt == 1:
                            break
                if resp is None or resp.status_code != 200:
                    continue

                data = resp.json()
                docs = [
                    d for d in data.get("response", {}).get("docs", [])
                    if not str(d.get("identifier") or "").lower().startswith("gov.uscourts.")
                ]
                logger.debug(
                    f"Internet Archive devolvió {len(docs)} documentos para '{q_variant}'"
                )
                if not docs:
                    continue

                query_slug = normalize_genre_slug(q_variant)
                query_tokens = [
                    normalize_genre_slug(token)
                    for token in re.findall(r"\w+", q_variant)
                    if len(token) > 1
                ]
                query_tokens = [token for token in query_tokens if token]

                def _relevance(doc: Dict[str, Any]) -> Tuple[int, int]:
                    raw_title = doc.get("title") or ""
                    if isinstance(raw_title, (list, tuple)):
                        raw_title = raw_title[0] if raw_title else ""
                    title_slug = normalize_genre_slug(str(raw_title))
                    if query_slug and title_slug == query_slug:
                        rank = 0
                    elif query_slug and query_slug in title_slug:
                        rank = 1
                    else:
                        missing = sum(
                            1 for token in query_tokens if token not in title_slug
                        )
                        rank = 2 + missing
                    try:
                        downloads = int(doc.get("downloads") or 0)
                    except (TypeError, ValueError):
                        downloads = 0
                    return rank, -downloads

                docs.sort(key=_relevance)
                tasks = [_inspect_doc(doc) for doc in docs[: min(len(docs), max(5, limit + 1))]]
                doc_results = await asyncio.gather(*tasks, return_exceptions=True)
                for doc_variants in doc_results:
                    if isinstance(doc_variants, list):
                        for r in doc_variants:
                            if r and r.get("download_url") not in seen_urls:
                                seen_urls.add(r.get("download_url"))
                                results.append(r)
                            if len(results) >= limit:
                                break
                    if len(results) >= limit:
                        break

                if results:
                    break

    except Exception as e:
        logger.warning(f"Aviso buscando en Archive.org ({type(e).__name__}): {e!r}")

    return results


async def search_open_library(query: str, limit: int = 3) -> List[Dict[str, Any]]:
    """Busca en Open Library de Internet Archive títulos libres de acceso público (sin DRM / préstamo cerrado)."""
    results: List[Dict[str, Any]] = []
    variants = build_query_variants(query)
    if not variants:
        return results

    ol_url = "https://openlibrary.org/search.json"
    ol_sem = asyncio.Semaphore(2)

    try:
        async with httpx.AsyncClient(timeout=7.0, follow_redirects=True, headers=HTTP_HEADERS) as client:
            async def _inspect_ol_doc(d: Dict[str, Any]) -> List[Dict[str, Any]]:
                # Filtrar estrictamente solo libros de acceso público real (no DRM ni préstamo borrowable)
                ebook_access = d.get("ebook_access")
                is_public_scan = d.get("public_scan_b", False)
                if ebook_access != "public" and not is_public_scan:
                    return []

                ia_ids = d.get("ia", [])
                if not ia_ids:
                    return []

                candidate_ids = [
                    candidate for candidate in ia_ids
                    if not candidate.endswith(("_daisy", "_chocr"))
                    and not str(candidate).lower().startswith("gov.uscourts.")
                ]
                if not candidate_ids:
                    return []

                title = d.get("title") or "Sin título"
                authors = d.get("author_name", [])
                author = clean_author_name(authors if authors else "Desconocido")
                first_pub = str(d.get("first_publish_year") or "").strip() or None
                language = normalize_language(d.get("language"))

                try:
                    best_ia = ""
                    best_files: Dict[str, Optional[Dict[str, Any]]] = {}
                    for candidate_id in candidate_ids[:2]:
                        file_buckets = await _fetch_archive_files(
                            client, candidate_id, sem=ol_sem, max_books=1
                        )
                        first_bucket = file_buckets[0] if file_buckets else {}
                        if any(first_bucket.values()):
                            best_ia = candidate_id
                            best_files = first_bucket
                            break
                    if not best_ia:
                        return []

                    primary_obj = best_files.get("epub") or best_files.get("pdf") or {}
                    b_title, b_author = clean_book_title_and_author(
                        title, author, str(primary_obj.get("name") or "")
                    )
                    if not _is_valid_book_result(b_title, b_author, query):
                        return []

                    doc_variants: List[Dict[str, Any]] = []
                    for f_fmt in ("epub", "pdf"):
                        f_obj = best_files.get(f_fmt)
                        if not f_obj:
                            continue
                        f_size = int(f_obj.get("size", 0) or 0)
                        fname = f_obj["name"]
                        dl_url = f"https://archive.org/download/{best_ia}/{urllib.parse.quote(fname, safe='/')}"
                        doc_variants.append({
                            "source": "Open Library",
                            "title": b_title,
                            "author": b_author,
                            "year": first_pub,
                            "language": language,
                            "format": f_fmt,
                            "filename": fname,
                            "size_bytes": f_size,
                            "size_str": format_size(f_size) if f_size else "Descarga directa",
                            "download_url": dl_url,
                            "identifier": f"ol_{best_ia}"
                        })
                    return doc_variants
                except Exception:
                    return []

            seen_ol_terms: set = set()
            for q_variant in variants:
                _, raw_terms = build_search_terms(q_variant)
                if not raw_terms or raw_terms.lower() in seen_ol_terms:
                    continue
                seen_ol_terms.add(raw_terms.lower())
                if len(seen_ol_terms) > 2:
                    break
                params = {"q": raw_terms, "limit": str(min(limit + 3, 6))}
                resp = await client.get(ol_url, params=params)
                if resp.status_code != 200:
                    continue

                docs = resp.json().get("docs", [])
                if not docs:
                    continue

                tasks = [_inspect_ol_doc(d) for d in docs[: min(len(docs), 4)]]
                doc_results = await asyncio.gather(*tasks, return_exceptions=True)
                for doc_variants in doc_results:
                    if isinstance(doc_variants, list):
                        for r in doc_variants:
                            if r:
                                results.append(r)
                            if len(results) >= limit:
                                break
                    if len(results) >= limit:
                        break
                if results:
                    break

    except Exception as e:
        logger.warning(f"Aviso buscando en OpenLibrary ({type(e).__name__}): {e!r}")

    return results


async def _search_gutenberg_direct(query: str, limit: int) -> List[Dict[str, Any]]:
    """Busca directamente en la web de Project Gutenberg."""
    results: List[Dict[str, Any]] = []
    gutenberg_search_url = "https://www.gutenberg.org/ebooks/search/"
    params = {"query": query, "submit_search": "Go!"}
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    }

    try:
        from bs4 import BeautifulSoup
        async with httpx.AsyncClient(timeout=4.5, follow_redirects=True, headers=headers) as client:
            resp = await client.get(gutenberg_search_url, params=params)
            if resp.status_code != 200:
                return results

            soup = BeautifulSoup(resp.text, "html.parser")
            book_items = soup.select("li.booklink")
            for item in book_items[: limit + 3]:
                a_link = item.select_one("a.link")
                if not a_link or not a_link.get("href"):
                    continue
                href = a_link["href"]
                m_id = re.search(r"/ebooks/(\d+)", href)
                if not m_id:
                    continue
                ebook_id = m_id.group(1)

                title_el = item.select_one(".title")
                raw_title = title_el.get_text(strip=True) if title_el else "Sin título"
                title, language = extract_title_language(raw_title)

                author_el = item.select_one(".subtitle")
                author = clean_author_name(author_el.get_text(strip=True) if author_el else "Desconocido")
                title, author = clean_book_title_and_author(title, author)
                if not _is_valid_book_result(title, author, query):
                    continue

                clean_fname = f"{_safe_export_stem(title, 40)}.epub"
                dl_url = f"https://www.gutenberg.org/ebooks/{ebook_id}.epub3.images"

                results.append({
                    "source": "Project Gutenberg",
                    "title": title,
                    "author": author,
                    "year": None,
                    "language": language,
                    "format": "epub",
                    "filename": clean_fname,
                    "size_bytes": 1024 * 1024,
                    "size_str": "~1.5 MB",
                    "download_url": dl_url,
                    "identifier": f"gutenberg_{ebook_id}"
                })
                if len(results) >= limit:
                    break
    except Exception as e:
        logger.debug(f"Aviso buscando directamente en Gutenberg: {e}")

    return results


async def _search_gutendex(query: str, limit: int) -> List[Dict[str, Any]]:
    """Consulta Gutendex para obtener idioma y formatos alternativos."""
    results: List[Dict[str, Any]] = []
    try:
        async with httpx.AsyncClient(timeout=3.5, follow_redirects=True, headers=HTTP_HEADERS) as client:
            resp = await client.get("https://gutendex.com/books/", params={"search": query})
            if resp.status_code != 200:
                return results

            items = resp.json().get("results", [])
            for item in items[: limit + 3]:
                formats = item.get("formats", {})
                epub_url = formats.get("application/epub+zip")
                pdf_url = formats.get("application/pdf")
                if not epub_url and not pdf_url:
                    continue

                authors_raw = item.get("authors", [])
                author_name = "Desconocido"
                if authors_raw:
                    author_name = clean_author_name([a.get("name", "") for a in authors_raw if a.get("name")])

                raw_title = re.sub(r"\s+", " ", item.get("title", "Sin título")).strip()
                title, language = extract_title_language(raw_title)
                title, author_name = clean_book_title_and_author(title, author_name)
                if not _is_valid_book_result(title, author_name, query):
                    continue
                languages = item.get("languages") or []
                language = normalize_language(languages[0]) if languages else language

                for fmt, dl_url in (("epub", epub_url), ("pdf", pdf_url)):
                    if not dl_url:
                        continue
                    clean_fname = f"{_safe_export_stem(title, 40)}.{fmt}"
                    results.append({
                        "source": "Project Gutenberg",
                        "title": title,
                        "author": author_name,
                        "year": None,
                        "language": language,
                        "format": fmt,
                        "filename": clean_fname,
                        "size_bytes": 1024 * 1024,
                        "size_str": "~1.5 MB",
                        "download_url": dl_url,
                        "identifier": f"gutenberg_{item.get('id')}"
                    })
    except Exception as e:
        logger.debug(f"Aviso buscando en Gutendex: {e}")

    return results


async def search_project_gutenberg(query: str, limit: int = 2) -> List[Dict[str, Any]]:
    """Busca en Project Gutenberg combinando su web y Gutendex (idioma y formatos)."""
    variants = build_query_variants(query)
    if not variants:
        return []

    merged: List[Dict[str, Any]] = []
    seen: set = set()

    for q_variant in variants[:2]:
        clean_q = re.sub(r"[^\w\s]", " ", q_variant).strip()
        if not clean_q:
            continue

        direct_result, gutendex_result = await asyncio.gather(
            _search_gutenberg_direct(clean_q, limit),
            _search_gutendex(clean_q, limit),
            return_exceptions=True,
        )
        direct = direct_result if isinstance(direct_result, list) else []
        gutendex = gutendex_result if isinstance(gutendex_result, list) else []

        gutendex_by_id: Dict[str, List[Dict[str, Any]]] = {}
        for item in gutendex:
            gid = str(item.get("identifier") or "").replace("gutenberg_", "")
            gutendex_by_id.setdefault(gid, []).append(item)

        for item in direct:
            identifier = item.get("identifier") or ""
            gid = identifier.replace("gutenberg_", "")
            related = gutendex_by_id.get(gid, [])

            if not item.get("language"):
                item["language"] = next((r.get("language") for r in related if r.get("language")), None)

            fmt = item.get("format") or "epub"
            if (identifier, fmt) not in seen:
                seen.add((identifier, fmt))
                merged.append(item)

            # Gutendex puede ofrecer PDF cuando la web no lo muestra en el resultado.
            for alt in related:
                alt_fmt = alt.get("format")
                if alt_fmt and alt_fmt != fmt and (identifier, alt_fmt) not in seen:
                    alt_copy = dict(alt)
                    alt_copy["title"] = item.get("title") or alt_copy.get("title")
                    alt_copy["author"] = item.get("author") or alt_copy.get("author")
                    alt_copy["year"] = item.get("year") or alt_copy.get("year")
                    seen.add((identifier, alt_fmt))
                    merged.append(alt_copy)

        for item in gutendex:
            key = (item.get("identifier"), item.get("format"))
            if key not in seen:
                seen.add(key)
                merged.append(item)

        if merged:
            break

    return merged[:limit]


def detect_language_from_text(value: str) -> Optional[str]:
    """Detecta un idioma dentro de una celda de tabla (p. ej. 'English [en]')."""
    return _known_language_label(value)


async def search_libgen(query: str, limit: int = 5) -> List[Dict[str, Any]]:
    """Busca libros en Library Genesis con fail-fast y evasión de bloqueos."""
    results: List[Dict[str, Any]] = []
    candidate_queries = [
        re.sub(r"[^\w\s]", " ", v).strip()
        for v in build_query_variants(query)
        if re.sub(r"[^\w\s]", " ", v).strip()
    ]
    # Deduplicar preservando orden
    dedup_queries: List[str] = []
    for cq in candidate_queries:
        if all(cq.lower() != existing.lower() for existing in dedup_queries):
            dedup_queries.append(cq)
    candidate_queries = dedup_queries[:4]
    if not candidate_queries:
        return results

    from bs4 import BeautifulSoup

    def _extract_tooltip_title(tooltip: str) -> str:
        if not tooltip or "<br>" not in tooltip.lower():
            return ""
        tail = re.split(r"<br\s*/?>", tooltip, flags=re.IGNORECASE)[-1].strip()
        # Ignorar códigos internos de subida como bok%3A978... o Buscandoestrellasfug_5656374
        if not tail or "bok%3a" in tail.lower() or re.search(r"_[0-9]{5,}$", tail):
            return ""
        # Quitar sufijo (Año, Editorial) al final del tooltip
        tail = re.sub(r"\s*\((?:19|20)\d{2}\s*,[^()]+\)\s*$", "", tail).strip()
        return tail

    def _parse_libgen_rows(html_text: str, mirror: str) -> List[Dict[str, Any]]:
        m_results: List[Dict[str, Any]] = []
        if "welcome to nginx" in html_text.lower() or "502 bad gateway" in html_text.lower():
            return m_results

        soup = BeautifulSoup(html_text, "html.parser")
        table = soup.find("table", {"id": "tablelibgen"}) or soup.find("table", {"class": "c"})
        if not table:
            return m_results

        rows = table.find_all("tr")
        for row in rows[1:]:
            tds = row.find_all("td")
            if len(tds) < 8:
                continue

            fmt = None
            for td in tds:
                txt = td.get_text(strip=True).lower()
                if txt in ["epub", "pdf"]:
                    fmt = txt
                    break
            if not fmt:
                continue

            ads_a = row.find(
                "a",
                href=lambda h: h and ("ads.php" in h or "get.php" in h or "library.lol" in h),
            )
            if not ads_a:
                continue

            raw_author = tds[1].get_text(" ", strip=True) if len(tds) > 1 else "Desconocido"
            raw_author_slug = normalize_genre_slug(clean_author_name(raw_author))

            title = ""
            tooltip_candidate = ""
            edition_links = row.find_all("a", href=lambda h: h and "edition.php" in h)
            if not edition_links:
                first_a = row.find("a", href=True)
                edition_links = [first_a] if first_a else []

            for cand_a in edition_links:
                t_tip = _extract_tooltip_title(str(cand_a.get("title") or ""))
                if t_tip and not tooltip_candidate:
                    tooltip_candidate = t_tip

                raw_fallback = re.sub(r"\s+", " ", cand_a.get_text(" ", strip=True)).strip()
                for itag in cand_a.find_all("i"):
                    itag.decompose()
                cleaned_t = re.sub(r"\s+", " ", cand_a.get_text(" ", strip=True)).strip()
                cleaned_t = re.sub(r"\b(?:97[89][\d\-]{10,14}|\d{9}[\dXx])\b[;\s]*", "", cleaned_t).strip(" -;:,")
                if cleaned_t and not re.fullmatch(r"[\d\s;,\-]+", cleaned_t) and not cleaned_t.upper().startswith("DOI:"):
                    if not raw_author_slug or normalize_genre_slug(cleaned_t) != raw_author_slug:
                        title = cleaned_t
                        break
                    if not title:
                        title = cleaned_t
                if raw_fallback and not re.fullmatch(r"[\d\s;,\-]+", raw_fallback) and not raw_fallback.upper().startswith("DOI:") and not title:
                    title = re.sub(r"\b(?:97[89][\d\-]{10,14}|\d{9}[\dXx])\b[;\s]*", "", raw_fallback).strip(" -;:,")

            if (not title or (raw_author_slug and normalize_genre_slug(title) == raw_author_slug)) and tooltip_candidate:
                title = tooltip_candidate

            title, author = clean_book_title_and_author(title, raw_author)
            if not _is_valid_book_result(title, author, query):
                continue

            # LibGen cambia el orden de columnas entre espejos. Detectamos
            # año, idioma y tamaño por su contenido en lugar de por posición.
            year = None
            language = None
            size_text = ""
            for td in tds[3:]:
                txt = td.get_text(" ", strip=True)
                if not txt:
                    continue
                if not language:
                    language = detect_language_from_text(txt)
                if not year and len(txt) <= 12:
                    y_match = re.fullmatch(r"(?:c\.?\s*)?((?:19|20)\d{2})", txt, re.IGNORECASE)
                    if y_match:
                        year = y_match.group(1)
                if not size_text and re.fullmatch(
                    r"\d+(?:[.,]\d+)?\s*(?:B|kB|KB|MB|GB)", txt, re.IGNORECASE
                ):
                    size_text = txt

            size_bytes = parse_libgen_size(size_text) if size_text else 2 * 1024 * 1024
            if size_bytes > MAX_DOWNLOAD_SIZE_BYTES:
                continue
            size_str = size_text or format_size(size_bytes)

            ads_href = ads_a["href"]
            ads_url = urllib.parse.urljoin(mirror, ads_href)

            md5_match = re.search(r"md5=([a-fA-F0-9]{32})", ads_href)
            md5_id = md5_match.group(1) if md5_match else f"{abs(hash(title))}"

            clean_fname = f"{_safe_export_stem(title, 45)}.{fmt}"

            m_results.append({
                "source": "Library Genesis",
                "title": title,
                "author": author,
                "year": year,
                "language": language,
                "format": fmt,
                "filename": clean_fname,
                "size_bytes": size_bytes,
                "size_str": size_str,
                "download_url": ads_url,
                "identifier": f"libgen_{md5_id}",
                "is_libgen": True,
            })
            if len(m_results) >= limit:
                break
        return m_results

    async def _query_mirror(mirror: str) -> List[Dict[str, Any]]:
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(3.8, connect=2.0),
                headers=LIBGEN_HEADERS,
                follow_redirects=True,
            ) as client:
                for q_variant in candidate_queries:
                    params = {
                        "req": q_variant,
                        "columns[]": ["t", "a"],
                        "objects[]": ["f"],
                        "topics[]": ["l", "f"],
                        "res": "25",
                        "filesuns": "all",
                    }
                    try:
                        resp = await client.get(f"{mirror}/index.php", params=params)
                    except httpx.TimeoutException:
                        continue
                    if resp.status_code != 200:
                        continue
                    parsed = _parse_libgen_rows(resp.text, mirror)
                    if parsed:
                        return parsed
        except Exception:
            pass
        return []

    active_mirrors = ["https://libgen.li", "https://libgen.la", "https://libgen.bz"]
    for mirror in active_mirrors:
        r = await _query_mirror(mirror)
        if r:
            results.extend(r)
            break

    return results


async def search_external_books(query: str, max_results: int = 10, limit: Optional[int] = None) -> List[Dict[str, Any]]:
    """
    Busca libros en fuentes concurrentes (Internet Archive, Open Library, Gutenberg y LibGen)
    con límite de tiempo estricto e independiente por fuente para evitar que el bot se quede colgado.

    - Reparte los resultados entre fuentes (round-robin) para que una sola no acapare la lista.
    - Conserva EPUB y PDF de una misma obra como variantes independientes.
    - Deduplica por título + autor + formato: así se muestran el mismo título con
      distintos autores y el mismo autor con distintos libros.
    """
    effective_limit = max(1, limit if limit is not None else max_results)
    source_limit = max(3, min(effective_limit, 6))

    async def _safe_search(coro, timeout_sec: float) -> List[Dict[str, Any]]:
        try:
            return await asyncio.wait_for(coro, timeout=timeout_sec)
        except Exception as e:
            logger.debug(f"Aviso en fuente de búsqueda externa ({timeout_sec}s): {e}")
            return []

    results_group = await asyncio.gather(
        _safe_search(search_internet_archive(query, limit=source_limit), 12.5),
        _safe_search(search_open_library(query, limit=min(source_limit, 4)), 9.5),
        _safe_search(search_project_gutenberg(query, limit=min(source_limit, 5)), 8.0),
        _safe_search(search_libgen(query, limit=source_limit), 10.5),
        return_exceptions=True,
    )

    source_order = ["Internet Archive", "Project Gutenberg", "Open Library", "Library Genesis"]
    grouped: Dict[str, List[Dict[str, Any]]] = {name: [] for name in source_order}
    for group in results_group:
        if not isinstance(group, list):
            continue
        for item in group:
            source = item.get("source") or "Otra fuente"
            grouped.setdefault(source, []).append(item)

    # Round-robin: una variante de cada fuente por vuelta.
    interleaved: List[Dict[str, Any]] = []
    max_len = max((len(items) for items in grouped.values()), default=0)
    for position in range(max_len):
        for source in source_order:
            items = grouped.get(source, [])
            if position < len(items):
                interleaved.append(items[position])
        for source, items in grouped.items():
            if source in source_order:
                continue
            if position < len(items):
                interleaved.append(items[position])

    seen_keys = set()
    seen_urls = set()
    unique_results: List[Dict[str, Any]] = []
    for item in interleaved:
        title_slug = normalize_genre_slug(item.get("title") or "")
        author_slug = normalize_genre_slug(item.get("author") or "")
        fmt = str(item.get("format") or "epub").lower().lstrip(".")

        if title_slug:
            key = (title_slug, author_slug, fmt)
        else:
            key = ("url", item.get("download_url") or "")

        url_key = str(item.get("download_url") or "").split("?", 1)[0]
        if key in seen_keys or (url_key and url_key in seen_urls):
            continue

        seen_keys.add(key)
        if url_key:
            seen_urls.add(url_key)
        unique_results.append(item)
        if len(unique_results) >= effective_limit:
            break

    return unique_results


# Alias de compatibilidad para evitar ImportError
search_books_online = search_external_books


def _validate_remote_url(url: str) -> str:
    """Valida esquema y host antes de hacer peticiones salientes."""
    raw = (url or "").strip()
    if not raw:
        raise ValueError("URL de descarga vacía.")

    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError("Solo se permiten URLs HTTP/HTTPS.")
    if parsed.username or parsed.password:
        raise ValueError("La URL contiene credenciales embebidas.")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("La URL no contiene un host válido.")
    if host in PRIVATE_HOSTNAMES or host.endswith((".local", ".internal", ".localhost")):
        raise ValueError("No se permiten destinos de red internos.")

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return raw
    if not ip.is_global:
        raise ValueError("No se permiten direcciones IP privadas o reservadas.")
    return raw


async def _close_response(resp: Any) -> None:
    close = getattr(resp, "aclose", None)
    if callable(close):
        try:
            await close()
        except Exception:
            pass


async def _open_response(
    client: httpx.AsyncClient,
    url: str,
    headers: Dict[str, str],
):
    """Abre una respuesta siguiendo redirecciones de forma segura y manual."""
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        _validate_remote_url(current)
        if hasattr(client, "build_request") and hasattr(client, "send"):
            request = client.build_request("GET", current, headers=headers)
            resp = await client.send(request, stream=True, follow_redirects=False)
        else:  # pragma: no cover - compatibilidad con clientes de prueba
            resp = await client.get(current, headers=headers)

        status = int(getattr(resp, "status_code", 0) or 0)
        if status in {301, 302, 303, 307, 308}:
            location = getattr(resp, "headers", {}).get("location")
            await _close_response(resp)
            if not location:
                raise RuntimeError("Redirección sin cabecera Location.")
            current = urllib.parse.urljoin(current, location)
            continue
        return resp, current

    raise RuntimeError("Demasiadas redirecciones al descargar el archivo.")


async def _read_limited(resp: Any, max_bytes: int) -> bytes:
    """Lee un cuerpo HTTP sin superar el límite, incluso sin Content-Length."""
    headers = getattr(resp, "headers", {}) or {}
    raw_length = headers.get("content-length")
    if raw_length:
        try:
            declared = int(raw_length)
        except (TypeError, ValueError):
            declared = 0
        if declared > max_bytes:
            raise ValueError(
                f"El archivo declarado pesa {declared / (1024 * 1024):.1f} MB, "
                f"excediendo el límite de {max_bytes / (1024 * 1024):.0f} MB."
            )

    chunks: List[bytes] = []
    total = 0
    aiter = getattr(resp, "aiter_bytes", None)
    if callable(aiter):
        async for chunk in aiter():
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(
                    f"El archivo excede el límite de {max_bytes / (1024 * 1024):.0f} MB."
                )
            chunks.append(chunk)
        return b"".join(chunks)

    # Compatibilidad con respuestas no streaming de tests o servidores.
    content = getattr(resp, "content", b"") or b""
    if len(content) > max_bytes:
        raise ValueError(
            f"El archivo excede el límite de {max_bytes / (1024 * 1024):.0f} MB."
        )
    return content


async def _open_with_retries(
    client: httpx.AsyncClient,
    url: str,
    headers: Dict[str, str],
):
    last_error: Optional[Exception] = None
    for attempt in range(DOWNLOAD_RETRY_ATTEMPTS):
        try:
            resp, final_url = await _open_response(client, url, headers)
            status = int(getattr(resp, "status_code", 0) or 0)
            if status in {429, 500, 502, 503, 504} and attempt + 1 < DOWNLOAD_RETRY_ATTEMPTS:
                await _close_response(resp)
                await asyncio.sleep(0.75 * (attempt + 1))
                continue
            return resp, final_url
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last_error = exc
            if attempt + 1 < DOWNLOAD_RETRY_ATTEMPTS:
                await asyncio.sleep(0.75 * (attempt + 1))
                continue
            raise
    raise last_error or RuntimeError("No se pudo abrir la descarga.")


async def download_book_bytes(download_url: str) -> Tuple[bytes, str]:
    """
    Descarga el archivo binario del libro asegurando que no exceda el límite de Telegram.
    Soporta descarga directa (Archive.org, Gutenberg) y resolución en 2 pasos de LibGen (ads.php -> get.php).
    Devuelve los bytes y el nombre de archivo limpio.

    La descarga se hace en streaming, con límite de tamaño, reintentos y sin
    desactivar la verificación TLS.
    """
    headers = dict(HTTP_HEADERS)

    async with httpx.AsyncClient(
        timeout=45.0,
        follow_redirects=False,
        headers=headers,
    ) as client:
        target_url = download_url
        req_headers = dict(headers)

        # Si es un enlace de LibGen que requiere resolver el botón GET desde ads.php
        if "ads.php" in download_url:
            base_url = download_url.split("/ads.php")[0]
            req_headers["Referer"] = f"{base_url}/index.php"
            ads_resp, ads_final_url = await _open_with_retries(
                client, download_url, req_headers
            )
            try:
                ads_status = int(getattr(ads_resp, "status_code", 0) or 0)
                if ads_status != 200:
                    raise RuntimeError(
                        f"No se pudo acceder a la página de descarga de LibGen ({ads_status})"
                    )
                ads_bytes = await _read_limited(ads_resp, 2 * 1024 * 1024)
            finally:
                await _close_response(ads_resp)
            ads_text = ads_bytes.decode("utf-8", errors="replace")

            from bs4 import BeautifulSoup
            soup = BeautifulSoup(ads_text, "html.parser")
            get_link = soup.find("a", string=lambda s: s and s.strip().upper() == "GET")
            get_href = None
            if get_link and get_link.get("href"):
                get_href = get_link["href"]
            else:
                m = re.search(r"href=[\"'](get\.php\?md5=[^\"']+)[\"']", ads_text)
                if m:
                    get_href = m.group(1)

            if not get_href:
                raise RuntimeError("No se encontró el enlace de descarga directa en LibGen.")

            target_url = urllib.parse.urljoin(ads_final_url, get_href)
            req_headers["Referer"] = ads_final_url

        resp, final_url = await _open_with_retries(client, target_url, req_headers)
        try:
            status = int(getattr(resp, "status_code", 0) or 0)
            if status == 403:
                raise RuntimeError(
                    "El archivo en el repositorio de origen requiere préstamo digital o "
                    "acceso restringido por derechos de autor. Selecciona otra opción de la lista "
                    "o sube tu archivo directamente."
                )
            if status != 200:
                raise RuntimeError(f"El servidor de origen respondió con código {status}")

            content_bytes = await _read_limited(resp, MAX_DOWNLOAD_SIZE_BYTES)
        finally:
            await _close_response(resp)

        if len(content_bytes) < 20:
            raise ValueError("El archivo descargado está vacío o corrupto.")

        # Comprobar que no sea una página HTML de error disfrazada de EPUB/PDF
        first_bytes = content_bytes[:200].lstrip().lower()
        if first_bytes.startswith((b"<!doctype", b"<html", b"<?xml", b"<head")):
            raise ValueError(
                "El servidor devolvió una página HTML en lugar del archivo binario del libro."
            )

        filename = ""
        cd = getattr(resp, "headers", {}).get("content-disposition", "")
        if "filename=" in cd:
            cd_match = re.search(r'filename=["\']?([^"\';]+)["\']?', cd)
            if cd_match:
                extracted = urllib.parse.unquote(cd_match.group(1).strip())
                if "." in extracted:
                    filename = extracted

        if not filename and "/" in final_url:
            path_part = final_url.split("?")[0].rstrip("/")
            raw_fname = urllib.parse.unquote(path_part.split("/")[-1])
            if raw_fname and "." in raw_fname:
                filename = raw_fname

        detected_format = detect_book_format(content_bytes, filename)
        filename = normalize_download_filename(filename, detected_format or "epub")
        if len(filename) > 180:
            stem, dot, ext = filename.rpartition(".")
            filename = f"{stem[:170]}.{ext}" if dot else filename[:180]

        return content_bytes, filename


async def ingest_downloaded_book(
    bot: Bot,
    session: AsyncSession,
    link: TelegramLink,
    chat_id: int,
    file_bytes: bytes,
    filename: str,
    original_meta: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """
    Procesa un libro descargado externamente y lo integra en la biblioteca de LibroSync:
    1. Inspecciona metadatos internos (EPUB Dublin Core o PDF).
    2. Clasifica y normaliza con Gemini AI (título, autor, género, año de publicación).
    3. Resuelve o crea el Topic correspondiente en Telegram.
    4. Envía el archivo vía Telegram Bot API al Topic.
    5. Guarda el registro en la base de datos.
    """
    ext = detect_book_format(file_bytes, filename) or (
        filename.rsplit(".", 1)[-1].lower() if "." in filename else "epub"
    )
    filename = normalize_download_filename(filename, ext)
    original = original_meta or {}

    internal_meta = extract_internal_book_metadata(file_bytes, ext)

    classification = await classify_book_with_gemini(
        filename=filename,
        caption=None,
        existing_topics=[t.genre for t in (await session.execute(select(Topic).where(Topic.telegram_link_id == link.id))).scalars().all()],
        internal_metadata=internal_meta
    )

    # La IA puede devolver "Desconocido" o el nombre numérico del archivo.
    # En ese caso preferimos el título/autor que ya traía el resultado de búsqueda.
    classified_title = _clean_meta_value(classification.get("title"))
    original_title = _clean_meta_value(original.get("title"))
    if (
        _looks_like_generic_title(classified_title, ext)
        and original_title
        and not _looks_like_generic_title(original_title, ext)
    ):
        title = original_title
    elif not _is_placeholder_metadata(classified_title):
        title = classified_title
    elif original_title:
        title = original_title
    else:
        title = filename.rsplit(".", 1)[0] or "Sin título"

    classified_author = _clean_meta_value(classification.get("author"))
    original_author = _clean_meta_value(original.get("author"))
    if not _is_placeholder_metadata(classified_author):
        author = classified_author
    elif original_author:
        author = original_author
    else:
        author = "Desconocido"

    classified_year = _clean_meta_value(classification.get("publication_year"))
    original_year = _clean_meta_value(original.get("year"))
    pub_year = (
        classified_year if not _is_placeholder_metadata(classified_year)
        else (original_year or "Desconocido")
    )

    classified_genre = _clean_meta_value(classification.get("genre"))
    genre = classified_genre if not _is_placeholder_metadata(classified_genre) else "General"
    suggested_emoji = classification.get("emoji") or get_genre_emoji(genre)
    if not isinstance(suggested_emoji, str) or not suggested_emoji.strip():
        suggested_emoji = get_genre_emoji(genre)

    stmt_books = select(Book).where(Book.telegram_link_id == link.id)
    b_res = await session.execute(stmt_books)
    existing_books = b_res.scalars().all()

    incoming_key = book_identity_key(title, author, ext)
    matching_book = next(
        (b for b in existing_books if book_identity_key(b.title, b.author, b.file_format) == incoming_key),
        None,
    )
    clean_chat_id = str(chat_id).replace("-100", "").replace("-", "")

    if matching_book and matching_book.telegram_message_id:
        dest_link = f"https://t.me/c/{clean_chat_id}/{matching_book.telegram_message_id}"
        return {
            "status": "duplicate",
            "title": matching_book.title,
            "author": matching_book.author,
            "genre": matching_book.genre,
            "publication_year": matching_book.publication_year or pub_year,
            "dest_link": dest_link,
            "file_format": ext
        }

    topic_id = None
    if link.forum_enabled:
        topic_id = await resolve_or_create_topic(
            session=session,
            bot=bot,
            telegram_link=link,
            genre=genre,
            suggested_emoji=suggested_emoji
        )

    series_name = classification.get("series_name")
    series_type = classification.get("series_type") or ("Saga" if series_name else "Autoconclusivo")
    series_order = classification.get("series_order")
    series_total = classification.get("series_total")
    has_sequel = classification.get("has_sequel")
    previous_book = classification.get("previous_book")
    next_book = classification.get("next_book")

    caption_meta = dict(classification)
    caption_meta.update({
        "title": title,
        "author": author,
        "genre": genre,
        "publication_year": pub_year,
        "emoji": suggested_emoji,
    })

    caption_text = format_book_full_description(
        book=caption_meta,
        chat_books=existing_books,
        clean_chat_id=clean_chat_id,
        current_topic_name=genre,
        current_topic_emoji=suggested_emoji,
        for_caption=True
    )

    clean_file_obj = io.BytesIO(file_bytes)
    clean_file_obj.name = build_book_filename(title, author, ext)

    try:
        sent_msg = await send_book_document(
            bot=bot,
            chat_id=chat_id,
            document=clean_file_obj,
            filename=clean_file_obj.name,
            caption=caption_text,
            topic_id=topic_id
        )
    except ThreadNotFoundError:
        if topic_id is not None:
            await delete_topic_by_thread_id(session, link.id, topic_id)
        topic_id = await resolve_or_create_topic(
            session=session,
            bot=bot,
            telegram_link=link,
            genre=genre,
            suggested_emoji=suggested_emoji
        )
        clean_file_obj = io.BytesIO(file_bytes)
        clean_file_obj.name = build_book_filename(title, author, ext)
        sent_msg = await send_book_document(
            bot=bot,
            chat_id=chat_id,
            document=clean_file_obj,
            filename=clean_file_obj.name,
            caption=caption_text,
            topic_id=topic_id
        )

    doc_info = getattr(sent_msg, "document", None)
    new_book = Book(
        user_id=link.user_id,
        title=title,
        author=author,
        genre=genre,
        source="download",
        telegram_link_id=link.id,
        telegram_message_id=sent_msg.message_id,
        telegram_topic_id=topic_id,
        telegram_file_id=getattr(doc_info, "file_id", None),
        file_unique_id=getattr(doc_info, "file_unique_id", None),
        file_format=ext,
        publication_year=pub_year,
        series_name=series_name,
        series_type=series_type,
        series_order=series_order,
        series_total=series_total,
        has_sequel=has_sequel,
        previous_book=previous_book,
        next_book=next_book,
        reading_progress=0.0
    )
    session.add(new_book)
    await session.commit()
    await session.refresh(new_book)

    dest_link = f"https://t.me/c/{clean_chat_id}/{sent_msg.message_id}"
    return {
        "status": "success",
        "book_id": new_book.id,
        "title": title,
        "author": author,
        "genre": genre,
        "publication_year": pub_year,
        "emoji": suggested_emoji,
        "file_format": ext,
        "dest_link": dest_link,
        "target_message_id": sent_msg.message_id,
        "assigned_topic_id": topic_id,
        "series_name": series_name,
        "series_type": series_type,
        "series_order": series_order,
        "series_total": series_total,
        "has_sequel": has_sequel,
        "previous_book": previous_book,
        "next_book": next_book
    }
