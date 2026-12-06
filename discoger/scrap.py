import re
import time
import logging
import discogs_client
from bs4 import BeautifulSoup


class ScrapeError(Exception):
    def __init__(self, message, cloudflare=False, rate_limited=False):
        super().__init__(message)
        self.cloudflare = cloudflare
        self.rate_limited = rate_limited


def fetch_image(d, release_id):
    try:
        info = d.release(release_id)
        return info.images[0]["uri"] if info.images else None
    except Exception as e:
        logging.warning("Could not fetch image for release %s: %s" % (release_id, e))
        return None


def get_stats(d, release_id, type_sell):
    """Marketplace numbers from the API (not behind the website's Cloudflare):
    {"num_for_sale": int, "lowest_price": float | None, "currency": str},
    or None on any API error (no data, never read as a change)."""
    # ponytail: marketplace stats may lag the site by a bit, so a fresh
    # listing can show up one cycle late
    try:
        if type_sell == "master":
            # all formats (the scrape keeps vinyl only): fallback alerts only
            data = d._get("%s/masters/%s" % (d._base_url, release_id))
            lowest, currency = data.get("lowest_price"), "USD"
        else:
            # ponytail: prices fixed to EUR, add a config key if a non-euro user shows up
            data = d._get("%s/marketplace/stats/%s?curr_abbr=EUR" % (d._base_url, release_id))
            price = data.get("lowest_price") or {}
            lowest, currency = price.get("value"), price.get("currency", "EUR")
    except Exception as e:
        logging.warning("Could not fetch marketplace stats for %s %s: %s" % (type_sell, release_id, e))
        return None
    num = data.get("num_for_sale")
    if not isinstance(num, int):
        # missing count is no data, never "nothing for sale"
        return None
    return {"num_for_sale": num, "lowest_price": lowest, "currency": currency}


def get_suggestion_price(d, release_id):
    try:
        _info = d.release(release_id)
        value = _info.price_suggestions.mint.value
        currency = _info.price_suggestions.mint.currency
        return "%s %s" % (round(value, 2), currency)
    except Exception as e:
        logging.warning("Could not fetch suggestion price for release %s: %s" % (release_id, e))
        return "Unknown"


def check_sales(http, discogs_url, disable_unofficial, release_id, type_sell):
    """Eligible listings on the first page, newest (highest id) first."""
    if type_sell == "master":
        url = f"{discogs_url}/sell/list?sort=listed%2Cdesc&limit=25&master_id={release_id}&format=Vinyl"
    else:
        url = f"{discogs_url}/sell/release/{release_id}?sort=listed%2Cdesc&limit=25"
    cloudflare = False
    rate_limited = False
    try:
        # ponytail: Cloudflare 403s and TLS hiccups (parallel handshakes) are
        # intermittent, a retry on the same session usually passes
        for attempt in range(3):
            try:
                response = http.get(url, timeout=10)
            except Exception as e:
                if attempt == 2:
                    raise
                logging.warning(
                    "Request error for release %s (attempt %s/3): %s"
                    % (release_id, attempt + 1, e)
                )
                time.sleep(2)
                continue
            # ponytail: 429 counts as a block (cycle abort) but is not retried,
            # retrying a rate limit 2s later only digs deeper
            rate_limited = response.status_code == 429
            cloudflare = response.status_code in (403, 429) or "cf-mitigated" in response.headers
            if not cloudflare or rate_limited:
                break
            logging.warning(
                "Cloudflare check FAILED for release %s (attempt %s/3, status %s, cf-ray %s)"
                % (release_id, attempt + 1, response.status_code, response.headers.get("cf-ray", "?"))
            )
            time.sleep(2)
        response.raise_for_status()
        logging.debug(
            "Cloudflare check OK for release %s (status %s)"
            % (release_id, response.status_code)
        )
    except Exception as e:
        logging.warning("Network error for release %s: %s" % (release_id, e))
        raise ScrapeError(str(e), cloudflare=cloudflare, rate_limited=rate_limited)

    soup = BeautifulSoup(response.text, "html.parser")

    table = soup.find_all("table", {"class": "mpitems"})
    if not table:
        logging.debug("No listings found for release %s" % release_id)
        return []

    sales = []
    rows = table[0].find_all("tr")
    for row in rows[1:]:
        item = row.find("a", {"class": "item_description_title"})
        price = row.find("span", {"class": "price"})

        if not item or not price:
            continue
        if "data-currency" not in price.attrs or "data-pricevalue" not in price.attrs:
            logging.warning(
                "Scraping structure changed: span.price missing data attributes for release %s" % release_id
            )
            continue
        if disable_unofficial and "Unofficial" in item.get_text():
            continue

        media_condition = "N/A"
        condition_p = row.find("p", {"class": "item_condition"})
        if condition_p:
            for span in condition_p.find_all("span"):
                classes = span.get("class", [])
                if (
                    "mplabel" not in classes
                    and "item_sleeve_condition" not in classes
                    and "has-tooltip" not in classes
                ):
                    text = "".join(t for t in span.strings if t.parent == span).strip()
                    if text:
                        media_condition = text
                        break

        sleeve_condition = "N/A"
        sleeve_span = row.find("span", {"class": "item_sleeve_condition"})
        if sleeve_span:
            sleeve_condition = sleeve_span.get_text(strip=True)

        shipping_from = "N/A"
        seller_info = row.find("td", {"class": "seller_info"})
        if seller_info:
            for li in seller_info.find_all("li"):
                if "Ships From:" in li.get_text():
                    shipping_from = li.get_text(strip=True).replace("Ships From:", "").strip()
                    break

        sales.append({
            "id": re.search(r"\d+", item["href"]).group(),
            "price": "{} {}".format(price["data-currency"], price["data-pricevalue"]),
            "url": "https://www.discogs.com{}".format(item["href"]),
            "media_condition": media_condition,
            "sleeve_condition": sleeve_condition,
            "shipping_from": shipping_from,
        })

    return sorted(sales, key=lambda sale: int(sale["id"]), reverse=True)


class DiscogerInfo:
    def __init__(self, url, d, release_id):
        self.url = url
        self.discogs = d

        if len(re.findall(r"\/master\/\d+", self.url)) == 1:
            self.media_type = "master"
        else:
            self.media_type = "release"

        self.release_id = release_id

    @property
    def release_info(self) -> dict:
        try:
            if self.media_type == "master":
                master = self.discogs.master(self.release_id)
                all_info = self.discogs.release(master.main_release.id)
            else:
                all_info = self.discogs.release(self.release_id)
        except discogs_client.exceptions.DiscogsAPIError as e:
            logging.error("Error fetching release %s: %s" % (self.release_id, e))
            raise

        return {
            "release_id": self.release_id,
            "artist": all_info.artists[0].name,
            "title": all_info.title,
            "url": self.url,
            "type": self.media_type,
            "image": all_info.images[0]["uri"] if all_info.images else None,
            "last_sell": dict(),
        }
