import json
import re
import unicodedata
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional, Tuple
from urllib.parse import quote_plus, urljoin

import requests
from bs4 import BeautifulSoup


def normalize(text: str) -> str:
    text = text.strip().casefold()
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"\s+", " ", text)
    return text


def slugify(text: str) -> str:
    text = normalize(text)
    text = re.sub(r"[^a-z0-9]+", "-", text)
    text = re.sub(r"-+", "-", text).strip("-")
    return text


def parse_yes_no(text: str) -> Optional[bool]:
    cleaned = normalize(text)
    if cleaned in {"var", "evet", "yes", "y", "ok", "tamam"}:
        return True
    if cleaned in {"yok", "hayir", "no", "n"}:
        return False
    return None


@dataclass
class TicketRecord:
    subject: str
    kind: str
    has_ticket: bool
    source: str = "manual"


@dataclass
class PendingRequest:
    subject: str
    stage: str
    kind: Optional[str] = None


@dataclass
class BubiletLookupResult:
    subject: str
    artist_name: str
    artist_url: str
    event_url: Optional[str]
    has_ticket: bool
    status: str
    date_text: Optional[str] = None
    venue: Optional[str] = None
    min_price: Optional[int] = None
    price_text: Optional[str] = None

    def signature(self) -> str:
        return "|".join(
            [
                self.status,
                self.date_text or "",
                self.venue or "",
                str(self.min_price or ""),
                self.event_url or "",
            ]
        )


@dataclass
class WatchRecord:
    subject: str
    kind: str = "person"
    enabled: bool = True
    auto_prepare: bool = True
    interval_minutes: int = 5
    last_checked_at: float = 0.0
    next_check_at: float = 0.0
    last_signature: str = ""
    last_status: str = ""
    last_prepared_signature: str = ""


@dataclass
class GeminiLookupHint:
    subject: Optional[str]
    kind: Optional[str]
    aliases: list[str]


class TicketStore:
    def __init__(self, path: Path):
        self.path = path
        self.records: list[TicketRecord] = []
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            self.records = []
            return
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.records = [TicketRecord(**item) for item in raw]

    def save(self) -> None:
        payload = [asdict(record) for record in self.records]
        self.path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def find(self, subject: str) -> list[TicketRecord]:
        query = normalize(subject)
        results: list[TicketRecord] = []
        for record in self.records:
            record_name = normalize(record.subject)
            if query == record_name or query in record_name or record_name in query:
                results.append(record)
        return results

    def upsert(self, subject: str, kind: str, has_ticket: bool, source: str) -> TicketRecord:
        normalized_subject = normalize(subject)
        for record in self.records:
            if normalize(record.subject) == normalized_subject and record.kind == kind:
                record.has_ticket = has_ticket
                record.source = source
                self.save()
                return record

        record = TicketRecord(subject=subject.strip(), kind=kind, has_ticket=has_ticket, source=source)
        self.records.append(record)
        self.save()
        return record


class WatchStore:
    def __init__(self, path: Path):
        self.path = path
        self.records: list[WatchRecord] = []
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            self.records = []
            return
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.records = [WatchRecord(**item) for item in raw]

    def save(self) -> None:
        payload = [asdict(record) for record in self.records]
        self.path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def upsert(
        self,
        subject: str,
        kind: str = "person",
        interval_minutes: int = 5,
        auto_prepare: bool = True,
    ) -> WatchRecord:
        normalized_subject = normalize(subject)
        for record in self.records:
            if normalize(record.subject) == normalized_subject:
                record.kind = kind
                record.enabled = True
                record.interval_minutes = max(1, int(interval_minutes))
                record.auto_prepare = auto_prepare
                self.save()
                return record
        record = WatchRecord(
            subject=subject.strip(),
            kind=kind,
            interval_minutes=max(1, int(interval_minutes)),
            auto_prepare=auto_prepare,
        )
        self.records.append(record)
        self.save()
        return record

    def remove(self, subject: str) -> bool:
        normalized_subject = normalize(subject)
        before = len(self.records)
        self.records = [record for record in self.records if normalize(record.subject) != normalized_subject]
        changed = len(self.records) != before
        if changed:
            self.save()
        return changed

    def list_active(self) -> list[WatchRecord]:
        return [record for record in self.records if record.enabled]

    def update_check_state(self, subject: str, *, checked_at: float, next_check_at: float, signature: str, status: str) -> None:
        normalized_subject = normalize(subject)
        for record in self.records:
            if normalize(record.subject) == normalized_subject:
                record.last_checked_at = checked_at
                record.next_check_at = next_check_at
                record.last_signature = signature
                record.last_status = status
                self.save()
                return

    def mark_prepared(self, subject: str, signature: str) -> None:
        normalized_subject = normalize(subject)
        for record in self.records:
            if normalize(record.subject) == normalized_subject:
                record.last_prepared_signature = signature
                self.save()
                return


class GeminiClient:
    def __init__(self, api_key: str, model: str = "gemini-1.5-flash"):
        self.api_key = api_key.strip()
        self.model = model

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def resolve_lookup(self, text: str) -> GeminiLookupHint:
        prompt = (
            "You resolve a ticket lookup request for Bubilet.\n"
            "Return only JSON with keys subject, kind, aliases.\n"
            "kind must be one of: person, group, null.\n"
            "subject should be the most likely person, artist, or group name.\n"
            "aliases should be a short array of alternative spellings or variants that may match the same subject.\n"
            "If you cannot find a subject, use null and an empty aliases array.\n\n"
            f"Message: {text}"
        )
        data = self._generate(prompt, max_output_tokens=120)
        try:
            payload = json.loads(data)
        except json.JSONDecodeError:
            return GeminiLookupHint(subject=None, kind=None, aliases=[])
        subject = payload.get("subject")
        kind = payload.get("kind")
        aliases = payload.get("aliases") or []
        if kind not in {"person", "group"}:
            kind = None
        if not isinstance(subject, str) or not subject.strip():
            subject = None
        if not isinstance(aliases, list):
            aliases = []
        clean_aliases = []
        for alias in aliases:
            if isinstance(alias, str) and alias.strip():
                alias = alias.strip()
                if alias not in clean_aliases:
                    clean_aliases.append(alias)
        return GeminiLookupHint(subject=subject, kind=kind, aliases=clean_aliases[:5])

    def _generate(self, prompt: str, max_output_tokens: int = 256) -> str:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/"
            f"models/{self.model}:generateContent?key={self.api_key}"
        )
        body = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0, "maxOutputTokens": max_output_tokens},
        }
        request = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Gemini request failed: {exc}") from exc

        candidates = payload.get("candidates", [])
        if not candidates:
            return ""
        parts = candidates[0].get("content", {}).get("parts", [])
        texts = [part.get("text", "") for part in parts if isinstance(part, dict)]
        return "\n".join(texts).strip()


class BubiletClient:
    BASE_URL = "https://www.bubilet.com.tr"

    def __init__(self, timeout: int = 20):
        self.timeout = timeout
        self._sitemap_urls: Optional[list[str]] = None

    def lookup(self, subject: str | list[str]) -> Optional[BubiletLookupResult]:
        for candidate in self._candidate_names(subject):
            result = self._lookup_name(candidate)
            if result is not None:
                return result
        return None

    def _candidate_names(self, subject: str | list[str]) -> list[str]:
        raw_candidates: list[str]
        if isinstance(subject, list):
            raw_candidates = [item for item in subject if isinstance(item, str)]
        else:
            raw_candidates = [subject]

        candidates: list[str] = []
        for item in raw_candidates:
            cleaned = re.sub(r"\s+", " ", item).strip()
            cleaned = re.sub(
                r"\b(bilet|ticket|var mi|varmi|aldi mi|aldimi|aldi|tuket|tukendi)\b.*$",
                "",
                cleaned,
                flags=re.IGNORECASE,
            ).strip()
            if not cleaned:
                continue
            candidates.append(cleaned)
            lowered = normalize(cleaned)
            for suffix in [" konseri", " konser", " etkinligi", " etkinlik", " biletleri", " bilet"]:
                if lowered.endswith(suffix.strip()):
                    candidates.append(cleaned[: -len(suffix)].strip())

        return [name for name in dict.fromkeys(candidates) if name]

    def _lookup_name(self, name: str) -> Optional[BubiletLookupResult]:
        artist_url = f"{self.BASE_URL}/sanatci/{slugify(name)}"
        try:
            html = self._fetch(artist_url)
        except urllib.error.HTTPError as exc:
            if exc.code in {404, 410}:
                sitemap_url = self._find_sitemap_artist_url(name)
                if sitemap_url:
                    return self._lookup_url(sitemap_url, name)
                return None
            raise

        soup = BeautifulSoup(html, "lxml")
        page_text = normalize(soup.get_text(" ", strip=True))
        artist_name = self._heading_text(soup) or name

        session_links = []
        seen = set()
        for a in soup.select('a[href*="/seans/"]'):
            href = a.get("href")
            if not href:
                continue
            full_url = urljoin(self.BASE_URL, href)
            if full_url in seen:
                continue
            seen.add(full_url)
            label = normalize(a.get_text(" ", strip=True))
            session_links.append((label, full_url))

        if session_links:
            return self._parse_session(session_links[0][1], artist_name, artist_url)

        if "tukendi" in page_text or "seans bulunamadi" in page_text:
            return BubiletLookupResult(
                subject=name,
                artist_name=artist_name,
                artist_url=artist_url,
                event_url=None,
                has_ticket=False,
                status="tukendi",
            )

        search_url = self._find_search_result_url(name)
        if search_url:
            if "/seans/" in search_url:
                return self._parse_session(search_url, artist_name, search_url)
            return self._lookup_url(search_url, name)

        sitemap_url = self._find_sitemap_artist_url(name)
        if sitemap_url and sitemap_url != artist_url:
            return self._lookup_url(sitemap_url, name)

        return None

    def _lookup_url(self, artist_url: str, subject: str) -> Optional[BubiletLookupResult]:
        try:
            html = self._fetch(artist_url)
        except urllib.error.HTTPError as exc:
            if exc.code in {404, 410}:
                return None
            raise

        soup = BeautifulSoup(html, "lxml")
        page_text = normalize(soup.get_text(" ", strip=True))
        artist_name = self._heading_text(soup) or subject

        session_links = []
        seen = set()
        for a in soup.select('a[href*="/seans/"]'):
            href = a.get("href")
            if not href:
                continue
            full_url = urljoin(self.BASE_URL, href)
            if full_url in seen:
                continue
            seen.add(full_url)
            label = normalize(a.get_text(" ", strip=True))
            session_links.append((label, full_url))

        if session_links:
            return self._parse_session(session_links[0][1], artist_name, artist_url)

        if "tukendi" in page_text or "seans bulunamadi" in page_text:
            return BubiletLookupResult(
                subject=subject,
                artist_name=artist_name,
                artist_url=artist_url,
                event_url=None,
                has_ticket=False,
                status="tukendi",
            )
        return None

    def _find_sitemap_artist_url(self, name: str) -> Optional[str]:
        urls = self._load_sitemap_urls()
        if not urls:
            return None

        needle = slugify(name).replace("-", "")
        normalized_name = normalize(name).replace(" ", "")
        candidates = []
        for url in urls:
            if "/sanatci/" not in url:
                continue
            compact = url.lower().replace("-", "").replace("/", "")
            if needle and needle in compact:
                candidates.append(url)
                continue
            if normalized_name and normalized_name in compact:
                candidates.append(url)
        return candidates[0] if candidates else None

    def _find_search_result_url(self, name: str) -> Optional[str]:
        try:
            response = requests.get(
                f"{self.BASE_URL}/arama?q={quote_plus(name)}",
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=self.timeout,
            )
            response.raise_for_status()
            html = response.text
        except Exception:
            return None

        urls = re.findall(r'href="([^"]+)"', html, flags=re.IGNORECASE)
        candidates = []
        needle = slugify(name).replace("-", "")
        normalized_name = normalize(name).replace(" ", "")
        for href in urls:
            if "/sanatci/" not in href and "/etkinlik/" not in href and "/seans/" not in href and "/bilet/" not in href:
                continue
            compact = href.lower().replace("-", "").replace("/", "")
            if needle and needle in compact:
                candidates.append(urljoin(self.BASE_URL, href))
                continue
            if normalized_name and normalized_name in compact:
                candidates.append(urljoin(self.BASE_URL, href))
        return candidates[0] if candidates else None

    def _load_sitemap_urls(self) -> list[str]:
        if self._sitemap_urls is not None:
            return self._sitemap_urls

        try:
            response = requests.get(
                f"{self.BASE_URL}/sitemap.xml",
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=self.timeout,
            )
            response.raise_for_status()
            xml = response.text
        except Exception:
            self._sitemap_urls = []
            return self._sitemap_urls

        self._sitemap_urls = re.findall(r"<loc>(.*?)</loc>", xml, flags=re.IGNORECASE)
        return self._sitemap_urls

    def _parse_session(self, session_url: str, artist_name: str, artist_url: str) -> Optional[BubiletLookupResult]:
        html = self._fetch(session_url)
        soup = BeautifulSoup(html, "lxml")
        lines = [line.strip() for line in soup.stripped_strings if line and line.strip()]
        page_text = " ".join(lines)
        normalized_text = normalize(page_text)

        title = self._heading_text(soup) or artist_name
        date_text = self._extract_date_text(lines)
        venue = self._extract_venue(lines, title)
        prices = self._extract_prices(page_text)
        if not prices:
            prices = self._extract_prices(normalized_text)

        min_price = min(prices) if prices else None
        price_text = None
        if prices:
            unique_prices = sorted(set(prices))
            if len(unique_prices) == 1:
                price_text = f"{unique_prices[0]} TL"
            else:
                price_text = f"{unique_prices[0]} TL'den basliyor"

        sold_out = "tukendi" in normalized_text and "satin al" not in normalized_text

        return BubiletLookupResult(
            subject=artist_name,
            artist_name=title,
            artist_url=artist_url,
            event_url=session_url,
            has_ticket=not sold_out,
            status="available" if not sold_out else "tukendi",
            date_text=date_text,
            venue=venue,
            min_price=min_price,
            price_text=price_text,
        )

    def _fetch(self, url: str) -> str:
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/126.0.0.0 Safari/537.36"
                )
            },
            method="GET",
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            return response.read().decode("utf-8", errors="replace")

    def _heading_text(self, soup: BeautifulSoup) -> Optional[str]:
        for selector in ["h1", "h2", "title"]:
            tag = soup.select_one(selector)
            if tag:
                text = tag.get_text(" ", strip=True)
                if text:
                    return text
        return None

    def _extract_prices(self, text: str) -> list[int]:
        prices = []
        for match in re.finditer(r"(\d[\d\.]*)\s*\u20ba", text):
            raw = match.group(1).replace(".", "")
            if raw.isdigit():
                prices.append(int(raw))
        return prices

    def _extract_date_text(self, lines: list[str]) -> Optional[str]:
        for chunk in lines:
            cleaned = chunk.strip()
            if re.search(r"\b\d{1,2}\s+\w+\s+\d{4}\b", cleaned):
                return cleaned.split("\u00b7", 1)[0].strip()
        for chunk in lines:
            cleaned = chunk.strip()
            if re.search(r"\b\d{1,2}\s+\w+\b", cleaned):
                return cleaned.split("\u00b7", 1)[0].strip()
        return None

    def _extract_venue(self, lines: list[str], title: Optional[str]) -> Optional[str]:
        candidates = list(lines)
        if title:
            candidates = [line for line in candidates if normalize(line) != normalize(title)]
        for line in candidates:
            if re.search(r"\b\d{1,2}\s+\w+\s+\d{4}\b", line):
                continue
            if "bilet" in normalize(line) or "satin" in normalize(line):
                continue
            if len(line) > 120:
                continue
            return line
        return None


class TicketAgent:
    def __init__(
        self,
        store: TicketStore,
        gemini: Optional[GeminiClient] = None,
        bubilet: Optional[BubiletClient] = None,
        watchstore: Optional[WatchStore] = None,
        checkout_bot: Optional[object] = None,
    ):
        self.store = store
        self.gemini = gemini
        self.bubilet = bubilet or BubiletClient()
        self.watchstore = watchstore
        self.checkout_bot = checkout_bot

    def _resolve_lookup(self, text: str) -> tuple[Optional[str], Optional[str], list[str]]:
        if self.gemini and self.gemini.available:
            try:
                hint = self.gemini.resolve_lookup(text)
                if hint.subject:
                    candidates = [hint.subject, *hint.aliases]
                    deduped = [item for item in dict.fromkeys(candidates) if item]
                    return hint.subject, hint.kind, deduped
            except Exception:
                pass

        subject, kind = self._local_extract(text)
        return subject, kind, [subject] if subject else []

    def _local_extract(self, text: str) -> Tuple[Optional[str], Optional[str]]:
        lowered = normalize(text)
        kind = None
        if any(marker in lowered for marker in ["grup", "ekip", "takim", "team"]):
            kind = "group"
        if any(marker in lowered for marker in ["kisi", "person", "isim", "ad"]):
            kind = kind or "person"

        match = re.search(
            r"^(?:adi|ad|isim|kisi|grup|ekip|takim|team|person)\s*[:=]?\s*([^\?\!\.,;]+)",
            text,
            flags=re.IGNORECASE,
        )
        subject = match.group(1).strip() if match else None
        if not subject:
            subject = re.split(
                r"\b(bilet|ticket|var mi|varmi|aldi mi|aldimi|aldi|var midir|varmidir)\b",
                text,
                maxsplit=1,
                flags=re.IGNORECASE,
            )[0].strip()
        if not subject:
            subject = text.strip()
        subject = re.sub(r"^[\s\-\:\?]+", "", subject).strip()
        subject = re.sub(r"\b(kime|hangi|bir|lutfen)\b\s*", "", subject, flags=re.IGNORECASE).strip()
        subject = re.sub(r"[\?\!\.,;]+$", "", subject).strip()
        if subject.lower() in {"bilet", "ticket", "var", "yok"}:
            subject = None
        return subject or None, kind

    def _extract(self, text: str) -> Tuple[Optional[str], Optional[str]]:
        subject, kind, _aliases = self._resolve_lookup(text)
        return subject, kind

    def _extract_kind(self, text: str) -> Optional[str]:
        lowered = normalize(text)
        if any(marker in lowered for marker in ["grup", "ekip", "takim", "team"]):
            return "group"
        if any(marker in lowered for marker in ["kisi", "person", "isim", "ad"]):
            return "person"
        return None

    def _lookup_bubilet(self, subject: str, kind: Optional[str], aliases: Optional[list[str]] = None) -> Optional[BubiletLookupResult]:
        try:
            result = self.bubilet.lookup([subject, *(aliases or [])])
        except Exception:
            result = None

        if result:
            self.store.upsert(subject=subject, kind=kind or "person", has_ticket=result.has_ticket, source="bubilet")
        return result

    def _format_result(self, result: BubiletLookupResult) -> str:
        if not result.has_ticket:
            return f"Bubilet'te {result.subject} icin etkinlik buldum ama biletler tukendi gibi gorunuyor."

        parts = [f"Bubilet'te {result.subject} icin en yakin etkinlik bulundu."]
        if result.date_text:
            parts.append(f"Tarih: {result.date_text}.")
        if result.venue:
            parts.append(f"Mekan: {result.venue}.")
        if result.price_text:
            parts.append(f"Fiyat: {result.price_text}.")
        if result.event_url:
            parts.append(f"Link: {result.event_url}")
        return " ".join(parts)

    def check_subject(self, subject: str, kind: Optional[str] = None) -> Optional[BubiletLookupResult]:
        resolved_subject, resolved_kind, aliases = self._resolve_lookup(subject)
        subject = resolved_subject or subject
        kind = resolved_kind or kind
        return self._lookup_bubilet(subject, kind, aliases=aliases)

    def format_watch_update(self, result: BubiletLookupResult) -> str:
        if not result.has_ticket:
            return f"Guncelleme: {result.subject} icin bilet durumu degisti ve tukendi gibi gorunuyor."
        return self._format_result(result)

    def poll_watchlist(self) -> list[str]:
        if not self.watchstore:
            return []

        updates: list[str] = []
        now = time.time()
        for record in self.watchstore.list_active():
            if record.next_check_at and record.next_check_at > now:
                continue
            previous_signature = record.last_signature
            resolved_subject, resolved_kind, aliases = self._resolve_lookup(record.subject)
            lookup_subject = resolved_subject or record.subject
            result = self._lookup_bubilet(lookup_subject, resolved_kind or record.kind, aliases=aliases)
            next_check_at = now + (max(1, record.interval_minutes) * 60)
            if result is None:
                self.watchstore.update_check_state(
                    record.subject,
                    checked_at=now,
                    next_check_at=next_check_at,
                    signature="not_found",
                    status="not_found",
                )
                continue
            signature = result.signature()
            self.watchstore.update_check_state(
                record.subject,
                checked_at=now,
                next_check_at=next_check_at,
                signature=signature,
                status=result.status,
            )
            if signature != previous_signature:
                updates.append(self.format_watch_update(result))
            if (
                self.checkout_bot is not None
                and record.auto_prepare
                and result.has_ticket
                and signature != record.last_prepared_signature
            ):
                try:
                    prepared, prep_message = self.checkout_bot.prepare_purchase([lookup_subject, *aliases])
                except Exception as exc:
                    prepared = False
                    prep_message = f"Checkout hazirlama hatasi: {exc}"
                updates.append(f"{record.subject}: {prep_message}")
                if prepared:
                    self.watchstore.mark_prepared(record.subject, signature)
        return updates

    def handle(self, text: str, pending: Optional[PendingRequest]) -> Tuple[str, Optional[PendingRequest]]:
        lowered = normalize(text)

        if lowered.startswith("watch "):
            if not self.watchstore:
                return "Watchlist kapali. Ana programda watchstore baglanmamis.", None
            parts = text.split()
            if len(parts) < 2:
                return "Ornek: watch Mabel Matiz 5", None
            if parts[-1].isdigit() and len(parts) >= 3:
                interval_minutes = int(parts[-1])
                subject = " ".join(parts[1:-1]).strip()
            else:
                interval_minutes = 5
                subject = " ".join(parts[1:]).strip()
            if not subject:
                return "Ornek: watch Mabel Matiz 5", None
            kind = self._extract_kind(subject) or "person"
            record = self.watchstore.upsert(subject, kind, interval_minutes=interval_minutes)
            return (
                f"Takibe aldim: {record.subject}. Her {record.interval_minutes} dakikada bir Bubilet'te kontrol ederim.",
                None,
            )

        if lowered.startswith("unwatch "):
            if not self.watchstore:
                return "Watchlist kapali. Ana programda watchstore baglanmamis.", None
            subject = text.split(" ", 1)[1].strip()
            if not subject:
                return "Ornek: unwatch Mabel Matiz", None
            removed = self.watchstore.remove(subject)
            return ("Takipten cikardim." if removed else "Bu isim watchlist'te yok."), None

        if lowered == "watchlist":
            if not self.watchstore:
                return "Watchlist kapali. Ana programda watchstore baglanmamis.", None
            active = self.watchstore.list_active()
            if not active:
                return "Watchlist bos. watch <isim> ile ekleyebilirsin.", None
            lines = []
            for record in active:
                lines.append(f"{record.subject} | {record.interval_minutes} dk | {record.last_status or 'pending'}")
            return "Watchlist:\n" + "\n".join(lines), None

        if pending:
            if pending.stage == "need_kind":
                kind = self._extract_kind(text)
                if kind is None:
                    return "Bu kisi mi grup mu? Kisa yazman yeterli: 'kisi' ya da 'grup'.", pending
                return (
                    f"Tamam, {pending.subject} bir {kind}. Bubilet'te kontrol ediyorum.",
                    PendingRequest(subject=pending.subject, stage="lookup", kind=kind),
                )

            if pending.stage == "lookup":
                result = self._lookup_bubilet(pending.subject, pending.kind)
                if result:
                    return self._format_result(result), None
                return f"Bubilet'te '{pending.subject}' icin sonuc bulamadim. Daha net isim yazabilir misin?", None

            return "Sadece isim ya da grup adi yazman yeterli.", None

        if lowered in {"yardim", "help", "?"}:
            return (
                "Bir kisi ya da grup adi yaz. Ornek: 'Mabel Matiz' veya 'Mavi Ekip'. "
                "Ben Bubilet'te en yakin etkinligi, tarihi ve fiyati kontrol ederim. "
                "'watch <isim>' ile 5 dakikada bir takip ettirebilirsin.",
                None,
            )

        subject, kind, aliases = self._resolve_lookup(text)
        if not subject:
            return "Kime ya da hangi gruba bakmam gerekiyor?", None

        result = self._lookup_bubilet(subject, kind, aliases=aliases)
        if result:
            return self._format_result(result), None

        matches = self.store.find(subject)
        if len(matches) == 1:
            record = matches[0]
            status = "var" if record.has_ticket else "yok"
            return f"Yerel kayda gore {record.subject} icin bilet {status}. Kaynak: {record.source}.", None

        if kind is None:
            return (
                f"'{subject}' icin Bubilet'te emin olamadim. Bu kisi mi grup mu? Kisa yazarsan tekrar deneyeyim.",
                PendingRequest(subject=subject, stage="need_kind"),
            )

        return f"'{subject}' icin Bubilet'te sonuc bulamadim. Istersen daha net adla tekrar deneyeyim.", None
