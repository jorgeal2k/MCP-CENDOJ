import os
import re
import io
import time
import logging
from typing import List, Optional, Dict, Any
from datetime import date
from playwright.async_api import async_playwright
from pypdf import PdfReader

from app.models import JurisprudenciaResult, SearchResponse

logger = logging.getLogger("cendoj_scraper")

class CendojScraper:
    # CENDOJ's results widget is JS-driven and can take 15-30s on a cold load, so
    # the wait must be comfortably above real-world latency to avoid flaky timeouts.
    RESULTS_TIMEOUT_MS = 60000

    def __init__(self, headless: Optional[bool] = None):
        # Allow override from env variable CENDOJ_HEADLESS, defaulting to True if not set
        if headless is None:
            env_headless = os.getenv("CENDOJ_HEADLESS", "true").lower()
            self.headless = env_headless == "true"
        else:
            self.headless = headless
            
        self.playwright = None
        self.browser = None
        self.context = None
        self.page = None
        self._captcha_ocr = None
        self.base_url = "https://www.poderjudicial.es/search/indexAN.jsp"
        self._init_cache()

    def _init_cache(self):
        try:
            cache_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".cache")
            os.makedirs(cache_dir, exist_ok=True)
            self.cache_db = os.path.join(cache_dir, "cendoj_cache.db")
            import sqlite3
            conn = sqlite3.connect(self.cache_db)
            cursor = conn.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS pdf_text_cache (
                    pdf_url TEXT PRIMARY KEY,
                    text TEXT,
                    cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.commit()
            conn.close()
        except Exception as e:
            logger.warning(f"Failed to initialize SQLite cache: {e}")
            self.cache_db = None

    def _get_cached_text(self, pdf_url: str) -> Optional[str]:
        if not hasattr(self, 'cache_db') or not self.cache_db:
            return None
        try:
            import sqlite3
            conn = sqlite3.connect(self.cache_db)
            cursor = conn.cursor()
            cursor.execute("SELECT text FROM pdf_text_cache WHERE pdf_url = ?", (pdf_url,))
            row = cursor.fetchone()
            conn.close()
            if row:
                logger.info(f"Cache hit for PDF URL: {pdf_url}")
                return row[0]
        except Exception as e:
            logger.warning(f"Error reading from cache: {e}")
        return None

    def _set_cached_text(self, pdf_url: str, text: str):
        if not hasattr(self, 'cache_db') or not self.cache_db:
            return
        try:
            import sqlite3
            conn = sqlite3.connect(self.cache_db)
            cursor = conn.cursor()
            cursor.execute("""
                INSERT OR REPLACE INTO pdf_text_cache (pdf_url, text)
                VALUES (?, ?)
            """, (pdf_url, text))
            conn.commit()
            conn.close()
            logger.info(f"Saved text to cache for PDF URL: {pdf_url}")
        except Exception as e:
            logger.warning(f"Error writing to cache: {e}")

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()

    async def start(self):
        logger.info(f"Starting Playwright scraper (headless={self.headless})...")
        self.playwright = await async_playwright().start()
        # CENDOJ rejects Playwright's bundled headless Chromium with HTTP 403.
        # Installed Google Chrome is accepted when the UA does not say HeadlessChrome.
        self.browser = await self.playwright.chromium.launch(
            channel="chrome",
            headless=self.headless,
            args=["--disable-web-security", "--no-sandbox"]
        )
        self.context = await self.browser.new_context(
            viewport={"width": 1280, "height": 1000},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
        self.page = await self.context.new_page()

    async def close(self):
        logger.info("Closing Playwright scraper...")
        if self.page:
            await self.page.close()
        if self.browser:
            await self.browser.close()
        if self.playwright:
            await self.playwright.stop()

    async def _dismiss_modal(self):
        try:
            # Check for the Aviso Legal close button and verify it is visible
            close_button = self.page.locator('button.close, button[data-dismiss="modal"]').first
            if await close_button.is_visible():
                logger.info("Dismissing Aviso Legal modal...")
                await close_button.click(timeout=2000)
                await self.page.wait_for_timeout(1000)
        except Exception as e:
            logger.warning(f"Error dismissing modal (might not be present): {e}")

    def _format_date(self, d_str: str) -> Optional[str]:
        if not d_str:
            return None
        # Convert YYYY-MM-DD to DD/MM/YYYY
        if '-' in d_str:
            parts = d_str.split('-')
            if len(parts) == 3 and len(parts[0]) == 4:
                return f"{parts[2]}/{parts[1]}/{parts[0]}"
        return d_str

    async def search(
        self,
        query: Optional[str] = None,
        fecha_desde: Optional[str] = None,
        fecha_hasta: Optional[str] = None,
        jurisdiccion: Optional[List[str]] = None,
        roj: Optional[str] = None,
        ecli: Optional[str] = None,
        n_resolucion: Optional[str] = None,
        n_recurso: Optional[str] = None,
        ponente: Optional[str] = None,
        norma: Optional[str] = None,
        localizacion: Optional[List[str]] = None,
        page_num: int = 1
    ) -> SearchResponse:
        logger.info(f"Navigating to CENDOJ search form: {self.base_url}")
        response = await self.page.goto(
            self.base_url,
            wait_until="domcontentloaded",
            timeout=30000,
        )
        if response is None:
            logger.error("CENDOJ no ha respondido: page.goto no devolvió respuesta HTTP")
            raise RuntimeError("CENDOJ no ha respondido")
        logger.info(f"CENDOJ respondió HTTP {response.status} en {response.url}")
        if response.status >= 400:
            logger.error(f"CENDOJ ha devuelto HTTP {response.status}")
            raise RuntimeError(f"CENDOJ ha devuelto HTTP {response.status}")
        await self.page.wait_for_load_state("networkidle")
        
        await self._dismiss_modal()

        # Focus and type sequentially to trigger autocomplete & Javascript states correctly if query is provided
        if query:
            logger.info(f"Typing search query: '{query}'")
            await self.page.focus("input#frmBusquedajurisprudencia_TEXT")
            await self.page.fill("input#frmBusquedajurisprudencia_TEXT", "")
            await self.page.locator("input#frmBusquedajurisprudencia_TEXT").press_sequentially(query, delay=30)

            # Handle autocomplete list dynamically if it appears within 3 seconds
            autocomplete_items = self.page.locator('ul.ui-autocomplete li')
            try:
                await autocomplete_items.first.wait_for(state="visible", timeout=3000)
                logger.info("Selecting first suggestion from autocomplete dropdown")
                await autocomplete_items.first.click()
                await self.page.wait_for_timeout(500)
            except Exception:
                logger.info("Autocomplete dropdown did not appear in time. Continuing with raw query...")

        # Fill advanced fields if provided
        if roj:
            logger.info(f"Filling ROJ: '{roj}'")
            await self.page.fill("input#frmBusquedajurisprudencia_ROJ", roj)
        if ecli:
            logger.info(f"Filling ECLI: '{ecli}'")
            await self.page.fill("input#frmBusquedajurisprudencia_ECLI", ecli)
        if n_resolucion:
            logger.info(f"Filling Nº Resolución: '{n_resolucion}'")
            await self.page.fill("input#frmBusquedajurisprudencia_NUMERORESOLUCION", n_resolucion)
        if n_recurso:
            logger.info(f"Filling Nº Recurso: '{n_recurso}'")
            await self.page.fill("input#frmBusquedajurisprudencia_NUMERORECURSO", n_recurso)
        if ponente:
            logger.info(f"Filling Ponente: '{ponente}'")
            await self.page.fill("input#frmBusquedajurisprudencia_PONENTE", ponente)
        if norma:
            logger.info(f"Filling Norma: '{norma}'")
            await self.page.fill("input#frmBusquedajurisprudencia_NORMA", norma)

        # Fill dates if provided
        if fecha_desde:
            formatted_desde = self._format_date(fecha_desde)
            logger.info(f"Filling fecha_desde: '{formatted_desde}'")
            await self.page.fill("input#frmBusquedajurisprudencia_FECHARESOLUCIONDESDE", formatted_desde)
            
        if fecha_hasta:
            formatted_hasta = self._format_date(fecha_hasta)
            logger.info(f"Filling fecha_hasta: '{formatted_hasta}'")
            await self.page.fill("input#frmBusquedajurisprudencia_FECHARESOLUCIONHASTA", formatted_hasta)

        # Select jurisdictions if provided
        if jurisdiccion:
            logger.info(f"Selecting jurisdictions: {jurisdiccion}")
            dropdown_btn = self.page.locator('div.btn-group:has(button#frmBusquedajurisprudencia_JURISDICCIONmultiselec) button.multiselect').first
            if await dropdown_btn.count() > 0:
                await dropdown_btn.click()
                await self.page.wait_for_timeout(500)
                
                # Check target jurisdictions
                for jur in jurisdiccion:
                    li_item = self.page.locator(f'div.btn-group:has(button#frmBusquedajurisprudencia_JURISDICCIONmultiselec) ul.multiselect-container li:has-text("{jur}")').first
                    if await li_item.count() > 0:
                        checkbox = li_item.locator('input[type="checkbox"]')
                        if await checkbox.count() > 0:
                            is_checked = await checkbox.is_checked()
                            if not is_checked:
                                label = li_item.locator('label')
                                await label.click()
                            
                # Close dropdown
                await dropdown_btn.click()
                await self.page.wait_for_timeout(500)

        # Select locations (Comunidades Autónomas) if provided
        if localizacion:
            logger.info(f"Selecting locations: {localizacion}")
            dropdown_btn = self.page.locator('div.btn-group:has(button#COMUNIDADmultiselec) button.multiselect').first
            if await dropdown_btn.count() > 0:
                await dropdown_btn.click()
                await self.page.wait_for_timeout(500)
                
                # Check target locations
                for loc in localizacion:
                    li_item = self.page.locator(f'div.btn-group:has(button#COMUNIDADmultiselec) ul.multiselect-container li:has-text("{loc}")').first
                    if await li_item.count() > 0:
                        checkbox = li_item.locator('input[type="checkbox"]')
                        if await checkbox.count() > 0:
                            is_checked = await checkbox.is_checked()
                            if not is_checked:
                                label = li_item.locator('label')
                                await label.click()
                            
                # Close dropdown
                await dropdown_btn.click()
                await self.page.wait_for_timeout(500)

        # Trigger search
        logger.info("Clicking search button...")
        await self.page.click("button#srcjur_search")
        
        # Wait for search results inside the search results container
        logger.info("Waiting for search results container to load...")
        try:
            await self.page.wait_for_selector('div#jurisprudenciaresults_searchresults a[id^="ref-"]', state="attached", timeout=self.RESULTS_TIMEOUT_MS)
        except Exception as e:
            # Check if there is an error message on page (e.g. no results found)
            body_text = await self.page.inner_text("body")
            if "no se han encontrado resultados" in body_text.lower() or "sin resultados" in body_text.lower():
                logger.info("Search returned 0 results.")
                return SearchResponse(total=0, results=[])
            else:
                logger.error(f"Timeout waiting for results: {e}")
                raise e

        # Handle pagination if page_num > 1
        if page_num > 1:
            logger.info(f"Navigating to page {page_num}...")
            # CENDOJ paginates through the JS helper `goToPage(...)`, reached from a
            # hidden page selector. The anchor tags are inside a `display:none`
            # dropdown, so Playwright cannot click them; call the helper instead.
            jumped = await self.page.evaluate(
                """(target) => {
                    if (typeof goToPage !== 'function') return false;
                    goToPage('jurisprudencia', target);
                    return true;
                }""",
                page_num,
            )

            if not jumped:
                logger.warning("goToPage() no está disponible; se intenta con el selector de página.")
                goto_input = self.page.locator('input[name="gotopage"]').first
                if await goto_input.count() == 0:
                    raise RuntimeError(
                        f"No se pudo navegar a la página {page_num}: el paginador del CENDOJ no está disponible."
                    )
                await goto_input.fill(str(page_num))
                await goto_input.press("Enter")

            try:
                await self.page.wait_for_selector('div.loading-results', state="hidden", timeout=15000)
                await self.page.wait_for_selector(
                    'div#jurisprudenciaresults_searchresults a[id^="ref-"]',
                    state="attached",
                    timeout=self.RESULTS_TIMEOUT_MS,
                )
            except Exception as e:
                raise RuntimeError(
                    f"No se pudo cargar la página {page_num} de resultados: {e}"
                ) from e

            # Confirm the widget actually moved to the requested page instead of
            # silently returning page 1 results.
            current_page = await self.page.evaluate(
                """() => {
                    const input = document.querySelector('input[name="gotopage"]');
                    return input ? parseInt(input.value, 10) : null;
                }"""
            )
            if current_page is not None and current_page != page_num:
                raise RuntimeError(
                    f"Se solicitó la página {page_num} pero CENDOJ devolvió la página {current_page}."
                )

        # Parse total results count
        body_text = await self.page.inner_text("body")
        total = 0
        total_match = re.search(r"(\d[\d\.]*)\s+resultados", body_text, re.IGNORECASE)
        if total_match:
            total_str = total_match.group(1).replace(".", "")
            total = int(total_str)
            logger.info(f"Total results: {total}")
        else:
            # Fallback to visible results count
            titles_count = await self.page.locator('div#jurisprudenciaresults_searchresults a[id^="ref-"]').count()
            total = titles_count
            logger.info(f"Could not parse total results string, using visible count: {total}")

        # Parse result cards
        results = []
        cards_locator = self.page.locator('div#jurisprudenciaresults_searchresults div.searchresult')
        count = await cards_locator.count()
        logger.info(f"Parsing {count} visible result items...")

        for i in range(count):
            try:
                card = cards_locator.nth(i)
                title_el = card.locator('a[id^="ref-"]').first
                if await title_el.count() == 0:
                    continue
                
                title_text = await title_el.inner_text()
                href = await title_el.get_attribute("href")
                
                if href and not href.startswith("http"):
                    href = f"https://www.poderjudicial.es{href}" if href.startswith("/") else f"https://www.poderjudicial.es/search/{href}"
                
                raw_id = await title_el.get_attribute("id")
                doc_id = raw_id.replace("ref-", "") if raw_id else f"doc_{i}"
                
                # Fetch metadata attributes
                roj = await title_el.get_attribute("data-roj")
                fechares = await title_el.get_attribute("data-fechares")
                fecha = None
                if fechares and len(fechares) == 8 and fechares.isdigit():
                    fecha = f"{fechares[:4]}-{fechares[4:6]}-{fechares[6:8]}"
                
                # Parse metadata text fields
                metadatos_el = card.locator('div.metadatos')
                ecli = None
                n_resolucion = None
                sede = None
                ponente = None
                n_recurso = None
                
                if await metadatos_el.count() > 0:
                    meta_text = await metadatos_el.inner_text()
                    ecli_match = re.search(r"ECLI:\s*([^\s\n\r]+)", meta_text, re.IGNORECASE)
                    if ecli_match:
                        ecli = ecli_match.group(1).strip()
                        
                    res_match = re.search(r"Nº de Resolución:\s*([^\s\n\r]+(?: [^\s\n\r]+)*)", meta_text, re.IGNORECASE)
                    if res_match:
                        n_resolucion = res_match.group(1).strip()
                        
                    mun_match = re.search(r"Municipio:\s*([^\n\r]+?)(?=\s{2,}|$)", meta_text, re.IGNORECASE)
                    if mun_match:
                        sede = mun_match.group(1).strip()
                        
                    pon_match = re.search(r"Ponente:\s*([^\n\r]+?)(?=\s{2,}|$)", meta_text, re.IGNORECASE)
                    if pon_match:
                        ponente = pon_match.group(1).strip()
                        
                    rec_match = re.search(r"Nº Recurso:\s*([^\s\n\r]+)", meta_text, re.IGNORECASE)
                    if rec_match:
                        n_recurso = rec_match.group(1).strip()
                
                # Resolve organo from title
                organo = None
                if " - ROJ:" in title_text:
                    left = title_text.split(" - ROJ:", 1)[0]
                    if ", a " in left:
                        organo = left.split(", a ", 1)[0].strip()
                    else:
                        organo = left.strip()
                else:
                    organo = title_text.strip()
                
                # Retrieve full summary from hidden div (prevents truncation!)
                resumen = None
                hidden_summary_el = card.locator('div.hddnsummary').first
                if await hidden_summary_el.count() > 0:
                    resumen = await hidden_summary_el.inner_text()
                else:
                    summary_el = card.locator('div.summary').first
                    if await summary_el.count() > 0:
                        resumen = await summary_el.inner_text()
                        if resumen.startswith("Resumen Automático:"):
                            resumen = resumen.replace("Resumen Automático:", "").strip()
                
                if resumen:
                    resumen = re.sub(r"\s*\(.*?\)\s*Ver más.*$", "", resumen, flags=re.IGNORECASE)
                    resumen = re.sub(r"\s*Ver más.*$", "", resumen, flags=re.IGNORECASE)
                    resumen = resumen.strip()

                results.append(JurisprudenciaResult(
                    id=doc_id,
                    titulo=title_text,
                    fecha=fecha,
                    organo=organo,
                    sede=sede,
                    ponente=ponente,
                    n_recurso=n_recurso,
                    n_resolucion=n_resolucion,
                    roj=roj,
                    ecli=ecli,
                    url_pdf=href,
                    resumen=resumen
                ))
            except Exception as e:
                logger.error(f"Error parsing item {i}: {e}", exc_info=True)
                continue

        return SearchResponse(total=total, results=results)

    def _pdf_bytes_or_none(self, body: bytes, status: int, url: str) -> Optional[bytes]:
        if body and (b"Descargas masivas" in body or "captcha.jsp" in url):
            logger.warning(f"CENDOJ pide captcha de descargas masivas en {url}")
            raise Exception(
                "CENDOJ exige el captcha de control de descargas masivas antes de entregar el PDF"
            )
        if status >= 400:
            logger.warning(f"PDF respondió HTTP {status} en {url}")
            return None
        if not body or not body.startswith(b"%PDF"):
            logger.warning(f"HTTP {status} en {url} no es un PDF ({len(body or b'')} bytes)")
            return None
        logger.info(f"PDF obtenido: HTTP {status}, {len(body)} bytes, {url}")
        return body

    CAPTCHA_MAX_ATTEMPTS = 6

    def _get_captcha_ocr(self):
        if self._captcha_ocr is None:
            import ddddocr
            logger.info("Cargando OCR de captchas (ddddocr)...")
            self._captcha_ocr = ddddocr.DdddOcr(show_ad=False)
        return self._captcha_ocr

    @staticmethod
    def _captcha_frame(page):
        return next((f for f in page.frames if "captcha.jsp" in f.url), None)

    async def _solve_captcha(self, page) -> bool:
        """Resuelve el captcha 'Control Descargas masivas' rellenando el formulario."""
        try:
            ocr = self._get_captcha_ocr()
        except Exception as e:
            logger.error(f"No se pudo cargar el OCR de captchas: {e}")
            return False

        for attempt in range(1, self.CAPTCHA_MAX_ATTEMPTS + 1):
            frame = self._captcha_frame(page)
            if frame is None:
                return True
            try:
                png = await frame.locator("img").first.screenshot(timeout=10000)
                answer = (ocr.classification(png) or "").strip()
            except Exception as e:
                logger.warning(f"No se pudo leer el captcha (intento {attempt}): {e}")
                await page.wait_for_timeout(1500)
                continue
            if not answer:
                logger.warning(f"OCR devolvió vacío (intento {attempt})")
                await page.wait_for_timeout(1000)
                continue
            logger.info(f"Captcha CENDOJ (intento {attempt}/{self.CAPTCHA_MAX_ATTEMPTS}): OCR='{answer}'")
            try:
                await frame.fill("#captcha", answer)
                await frame.press("#captcha", "Enter")
            except Exception as e:
                logger.warning(f"No se pudo enviar el captcha: {e}")
                await page.wait_for_timeout(1500)
                continue

            # Esperar a que el captcha desaparezca (acierto) o cambie la imagen (fallo)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                await page.wait_for_timeout(500)
                frame = self._captcha_frame(page)
                if frame is None:
                    logger.info("Captcha resuelto.")
                    return True
                try:
                    current = await frame.locator("img").first.screenshot(timeout=2000)
                except Exception:
                    continue
                if current != png:
                    break

        solved = self._captcha_frame(page) is None
        if not solved:
            logger.warning(f"Captcha no resuelto tras {self.CAPTCHA_MAX_ATTEMPTS} intentos")
        return solved

    async def download_pdf_bytes(self, pdf_url: str) -> bytes:
        # CENDOJ blocks non-browser clients (httpx gets HTTP 403) and its PDF
        # viewer does not trigger expect_download. Chrome loads the document
        # page, the 'Descargas masivas' captcha is solved with OCR in the same
        # session, and the PDF is fetched with fetch() from that page.
        logger.info(f"Resolving real PDF URL from container: {pdf_url}")
        pdf_bytes = None
        real_pdf_url = None
        temp_page = await self.context.new_page()
        try:
            logger.info("Resolving real PDF URL from container page...")
            await temp_page.goto(pdf_url, timeout=30000, wait_until="domcontentloaded")
            try:
                await temp_page.wait_for_load_state("networkidle", timeout=15000)
            except Exception as e:
                logger.info(f"networkidle no llegó en la ficha: {e}")

            if self._captcha_frame(temp_page) is not None:
                logger.info("CENDOJ pide el captcha de control de descargas; resolviendo con OCR...")
                await self._solve_captcha(temp_page)

            real_pdf_el = temp_page.locator('object[data*="accessToPDF"], a[href*="accessToPDF"]')
            if await real_pdf_el.count() > 0:
                element = real_pdf_el.first
                tag_name = await element.evaluate("el => el.tagName.toLowerCase()")
                attr = "data" if tag_name == "object" else "href"
                real_pdf_url = await element.get_attribute(attr)

            if real_pdf_url and not real_pdf_url.startswith("http"):
                real_pdf_url = (
                    f"https://www.poderjudicial.es{real_pdf_url}"
                    if real_pdf_url.startswith("/")
                    else f"https://www.poderjudicial.es/search/{real_pdf_url}"
                )
            if real_pdf_url:
                logger.info(f"Resolved real PDF URL successfully: {real_pdf_url}")

            target = real_pdf_url or pdf_url
            logger.info(f"Pidiendo el PDF desde la página autenticada: {target}")
            result = await temp_page.evaluate(
                """async (url) => {
                    const r = await fetch(url, {credentials: 'include'});
                    const buf = new Uint8Array(await r.arrayBuffer());
                    let bin = '';
                    for (let i = 0; i < buf.length; i++) bin += String.fromCharCode(buf[i]);
                    return {status: r.status, ct: r.headers.get('content-type'), b64: btoa(bin)};
                }""",
                target,
            )
            import base64
            body = base64.b64decode(result["b64"])
            pdf_bytes = self._pdf_bytes_or_none(body, result["status"], target)
            logger.info(
                f"fetch del PDF: HTTP {result['status']} ({result['ct']}), {len(body)} bytes"
            )
            if pdf_bytes is None:
                raise Exception(f"HTTP error status: {result['status']}")
        finally:
            await temp_page.close()

        if not pdf_bytes or len(pdf_bytes) < 100:
            raise Exception("El PDF descargado está vacío o no es válido.")

        return pdf_bytes

    async def download_pdf_text(self, pdf_url: str) -> str:
        logger.info(f"Downloading PDF resolution from: {pdf_url}")
        
        # Check cache first
        cached_text = self._get_cached_text(pdf_url)
        if cached_text:
            return cached_text
            
        pdf_bytes = await self.download_pdf_bytes(pdf_url)

        # Extract text using PyPDF
        logger.info("Extracting text from PDF...")
        try:
            pdf_file = io.BytesIO(pdf_bytes)
            reader = PdfReader(pdf_file)
            text_parts = []
            for idx, page in enumerate(reader.pages):
                text = page.extract_text()
                if text:
                    text_parts.append(text)
            
            full_text = "\n".join(text_parts)
            logger.info(f"Extracted {len(full_text)} characters.")
            self._set_cached_text(pdf_url, full_text)
            return full_text
        except Exception as e:
            logger.error(f"Error parsing PDF file: {e}")
            raise Exception(f"Error de lectura en el formato PDF: {e}")

