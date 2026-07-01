from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

from ticket_agent import BubiletClient, BubiletLookupResult, normalize


@dataclass
class CategoryChoice:
    event_url: str
    ticket_url: str
    price: int
    label: str


class BubiletCheckoutBot:
    def __init__(self, base_dir: Path):
        self.base_dir = base_dir
        self.profile_dir = base_dir / ".bubilet-profile"
        self._playwright = None
        self._browser = None
        self._page = None
        self._context = None

    def close(self) -> None:
        try:
            if self._context is not None:
                self._context.close()
        finally:
            self._context = None
            self._page = None
            self._browser = None
            if self._playwright is not None:
                self._playwright.stop()
            self._playwright = None

    def _ensure_page(self):
        if self._page is not None and not self._page.is_closed():
            return self._page

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._playwright = sync_playwright().start()
        browser_type = self._playwright.chromium
        try:
            self._context = browser_type.launch_persistent_context(
                user_data_dir=str(self.profile_dir),
                headless=False,
                viewport={"width": 1440, "height": 1100},
                args=["--start-maximized"],
            )
        except Exception:
            self._context = browser_type.launch_persistent_context(
                user_data_dir=str(self.profile_dir),
                headless=False,
                viewport={"width": 1440, "height": 1100},
            )
        self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
        return self._page

    def _fetch_html(self, url: str) -> str:
        response = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=30,
        )
        response.raise_for_status()
        return response.text

    def choose_cheapest_category(self, subject: str | list[str]) -> Optional[CategoryChoice]:
        client = BubiletClient()
        lookup = client.lookup(subject)
        if lookup is None:
            return None
        event_url = lookup.event_url or lookup.artist_url
        html = self._fetch_html(event_url)
        soup = BeautifulSoup(html, "lxml")
        choices: list[CategoryChoice] = []

        for a in soup.find_all("a", href=True):
            text = " ".join(a.get_text(" ", strip=True).split())
            if text != "Satın Al":
                continue

            card = a
            for _ in range(3):
                if card.parent is None:
                    break
                card = card.parent
            block_text = " ".join(card.get_text(" ", strip=True).split())
            price_match = re.search(r"(\d[\d\.]*)\s*₺", block_text)
            if not price_match:
                continue
            price = int(price_match.group(1).replace(".", ""))
            href = a["href"]
            ticket_url = urljoin("https://www.bubilet.com.tr", href)
            choices.append(CategoryChoice(event_url=event_url, ticket_url=ticket_url, price=price, label=block_text))

        if not choices:
            return None

        choices.sort(key=lambda item: item.price)
        return choices[0]

    def prepare_purchase(self, subject: str | list[str]) -> tuple[bool, str]:
        choice = self.choose_cheapest_category(subject)
        if choice is None:
            return False, f"Bubilet'te '{subject}' icin uygun kategori bulamadim."

        page = self._ensure_page()
        page.goto(choice.ticket_url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3000)

        if "/misafir" in page.url:
            return (
                False,
                "Bubilet giris sayfasi acildi. Bu profile ile bir kez manuel giris yapman gerekiyor. "
                "Giris tamamlaninca ayni arka plan profilinde devam edecegim."
            )

        self._try_click_seat_or_continue(page)
        if self._looks_like_payment(page):
            return True, f"'{subject}' icin en ucuz kategori actim ve odeme ekranina kadar geldim."
        return False, f"'{subject}' icin kategori actim, ama sonraki adimi otomatik tamamlayamadim. Sayfa acik."

    def _looks_like_payment(self, page) -> bool:
        url = normalize(page.url)
        if any(token in url for token in ["odeme", "payment", "checkout", "pay"]):
            return True
        body = normalize(page.locator("body").inner_text(timeout=5000) if page.locator("body").count() else "")
        if any(token in body for token in ["kart numarasi", "cvv", "son kullanma", "odeme", "payment"]):
            return True
        return False

    def _try_click_seat_or_continue(self, page) -> None:
        selectors = [
            "button:has-text('Devam')",
            "button:has-text('İleri')",
            "button:has-text('Ileri')",
            "button:has-text('Ödemeye Geç')",
            "button:has-text('Odeme')",
            "button:has-text('Satın Al')",
            "button:has-text('Satin Al')",
            "a:has-text('Devam')",
            "a:has-text('İleri')",
            "a:has-text('Ileri')",
            "a:has-text('Ödemeye Geç')",
            "a:has-text('Odeme')",
            "a:has-text('Satın Al')",
            "a:has-text('Satin Al')",
        ]

        for _ in range(8):
            if self._looks_like_payment(page):
                return

            clicked = self._click_first_matching(page, selectors)
            if clicked:
                page.wait_for_timeout(2000)
                continue

            if self._click_first_available_seat(page):
                page.wait_for_timeout(2000)
                continue

            break

    def _click_first_matching(self, page, selectors: list[str]) -> bool:
        for selector in selectors:
            loc = page.locator(selector)
            if loc.count() == 0:
                continue
            try:
                for index in range(loc.count()):
                    item = loc.nth(index)
                    if item.is_visible() and item.is_enabled():
                        item.click(timeout=5000)
                        return True
            except Exception:
                continue
        return False

    def _click_first_available_seat(self, page) -> bool:
        script = """
            () => {
                const candidates = Array.from(document.querySelectorAll('button, a, div, span, [role="button"]'));
                const seatRe = /^(?:[A-Z]\\d+|\\d+)$/;
                const ignoreRe = /^(?:satın al|satin al|devam|ileri|odeme|ödeme|giriş|giris|pay|continue|buy)$/i;
                for (const el of candidates) {
                    const text = (el.innerText || el.textContent || '').trim();
                    if (!text || ignoreRe.test(text)) continue;
                    if (!seatRe.test(text)) continue;
                    const style = window.getComputedStyle(el);
                    if (style.display === 'none' || style.visibility === 'hidden') continue;
                    if (el.closest('[aria-disabled="true"], .disabled, .is-disabled')) continue;
                    el.click();
                    return true;
                }
                return false;
            }
        """
        try:
            return bool(page.evaluate(script))
        except Exception:
            return False
